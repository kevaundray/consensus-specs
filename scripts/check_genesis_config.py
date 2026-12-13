"""
Check that every PQ reference case that carries a config.yaml had its state
built under that config.

As a pytest plugin (`-p check_genesis_config`, with this directory on
PYTHONPATH and GENESIS_CONFIG_LOG naming a directory), it records, for every
test, the config under which each state it takes from `with_custom_state`
(`with_state` and the like) was built.
Run as a script, it compares those records with the config.yaml files the same
run wrote:

    GENESIS_CONFIG_LOG=<log dir> PYTHONPATH=scripts PYTEST_ADDOPTS="-p check_genesis_config" \
        make test reftests=true fork=pq preset=<preset> REFTESTS_DIR=<reftests dir>
    uv run python scripts/check_genesis_config.py <log dir> <reftests dir> <preset>
"""

import json
import os
import sys
from pathlib import Path

FORK_EPOCH = "_FORK_EPOCH"


def basic(v):
    from eth_consensus_specs.test.context import _get_basic_value

    v = _get_basic_value(v)
    if isinstance(v, bytes):
        # config.yaml writes byte values as unquoted hex, which YAML reads as an integer
        return int.from_bytes(v, "big")
    if isinstance(v, list):
        return [basic(x) for x in v]
    if isinstance(v, dict):
        return {k: basic(x) for k, x in v.items()}
    return v if isinstance(v, int) else str(v)


_current = {}


class _RecordingCache:
    """
    Wraps the state cache of ``with_custom_state``: every state a test takes
    is read from it, and its key holds the hash of the config the state was
    built under. Record that config on every read.
    """

    def __init__(self, inner, log):
        self.inner = inner
        self.log = log
        self.configs = {}
        self.built = None

    def __contains__(self, key):
        return key in self.inner

    def __setitem__(self, key, value):
        self.configs[key] = self.built
        self.inner[key] = value

    def __getitem__(self, key):
        if _current:
            record = {**_current, "fork": key[0], "config": self.configs[key]}
            with self.log.open("a") as f:
                f.write(json.dumps(record) + "\n")
        return self.inner[key]


def pytest_configure(config):
    log_dir = os.environ.get("GENESIS_CONFIG_LOG")
    if not log_dir:
        return
    from eth_consensus_specs.test import context

    prepare = context._prepare_state
    # A plain dict: an LRU could evict a key whose config is still recorded
    cache = _RecordingCache({}, Path(log_dir) / f"{os.getpid()}.jsonl")
    context._custom_state_cache_dict = cache

    def recording_prepare_state(balances_fn, threshold_fn, spec, phases, builder_count):
        cache.built = basic(spec.config._asdict())
        return prepare(balances_fn, threshold_fn, spec, phases, builder_count)

    context._prepare_state = recording_prepare_state


def pytest_runtest_setup(item):
    _current.clear()
    _current.update(test=item.originalname, module=item.module.__name__)


def pytest_runtest_teardown(item):
    _current.clear()


def main(log_dir, root, preset):
    from ruamel.yaml import YAML

    yaml = YAML(typ="safe")
    built = {}
    for path in Path(log_dir).glob("*.jsonl"):
        for line in path.read_text().splitlines():
            record = json.loads(line)
            if ".test.pq." in record["module"]:
                built.setdefault(record["test"].removeprefix("test_"), []).append(record)

    base = root / preset / "pq"
    rows = []
    for cfg_path in sorted(base.rglob("config.yaml")):
        case = cfg_path.parent
        runner, handler, _, name = case.relative_to(base).parts
        records = built.get(name, [])
        if len({record["module"] for record in records}) > 1:
            # Tests of the same name in several modules: compare against those
            # of the module whose directory names the runner, if any
            records = [r for r in records if f".test.pq.{runner}." in r["module"]] or records
        emitted = yaml.load(cfg_path.read_text())
        mismatch = {}
        for record in records:
            for k, v in record["config"].items():
                if k in emitted and emitted[k] != v:
                    mismatch[k] = (v, emitted[k])
        rows.append((f"{runner}/{handler}/{name}", len(records), mismatch))

    def show(mismatch):
        epochs = [k for k in mismatch if k.endswith(FORK_EPOCH)]
        parts = [f"{k}: built {b}, emitted {e}" for k, (b, e) in mismatch.items() if k not in epochs]
        if epochs:
            parts.append(f"and {len(epochs)} fork epochs")
        return ", ".join(parts)

    no_record = [r for r in rows if r[1] == 0]
    epochs_only = [r for r in rows if r[2] and all(k.endswith(FORK_EPOCH) for k in r[2])]
    other = [r for r in rows if any(not k.endswith(FORK_EPOCH) for k in r[2])]
    print(f"# {preset}: {len(rows)} cases with a config.yaml, {len(rows) - len(no_record)} with a recorded state")
    print(f"# built under a config that differs from config.yaml in a non-fork-epoch key: {len(other)}")
    for case, _, mismatch in other:
        print(f"  {case} | {show(mismatch)}")
    print(f"# built under a config that differs only in fork epochs: {len(epochs_only)}")
    for case, _, mismatch in epochs_only:
        emitted = sorted({e for k, (_, e) in mismatch.items()})
        print(f"  {case} | {len(mismatch)} fork epochs, emitted {emitted}")
    print(f"# no state built through with_custom_state (not checked): {len(no_record)}")
    for case, _, _ in no_record:
        print(f"  {case}")


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
