"""
Replay every PQ fork, epoch_processing and sanity case that carries a
config.yaml, with its config and without it, and check that the config's fork
epochs agree with the case's states.

Usage: uv run python scripts/check_pq_case_configs.py <reftests dir> <preset>
"""

import sys
from multiprocessing import get_context
from importlib import import_module
from pathlib import Path

from eth_utils import encode_hex
from ruamel.yaml import YAML
from snappy import decompress

from eth_consensus_specs.test.context import (
    _get_basic_value,
    get_copy_of_spec,
    spec_with_config_overrides,
)
from eth_consensus_specs.utils import bls, xmss

FAR_FUTURE = 2**64 - 1
FORKS = [
    "altair",
    "bellatrix",
    "capella",
    "deneb",
    "electra",
    "fulu",
    "gloas",
    "heze",
    "pq",
]
RUNNERS = ["fork", "epoch_processing", "sanity"]

root, preset = Path(sys.argv[1]), sys.argv[2]
yaml = YAML(typ="safe")
pq = import_module(f"eth_consensus_specs.pq.{preset}")
heze = import_module(f"eth_consensus_specs.heze.{preset}")


def basic(v):
    v = _get_basic_value(v)
    if isinstance(v, bytes):
        # config.yaml writes byte values as unquoted hex, which YAML reads as an integer
        return int.from_bytes(v, "big")
    if isinstance(v, list):
        return [basic(x) for x in v]
    if isinstance(v, dict):
        return {k: basic(x) for k, x in v.items()}
    return v if isinstance(v, int) else str(v)


DEFAULT = basic(pq.config._asdict())


def load(path, typ):
    return typ.decode_bytes(decompress(path.read_bytes()))


def derived_version(cfg, epoch):
    version = cfg["GENESIS_FORK_VERSION"]
    for fork in FORKS:
        if cfg[f"{fork.upper()}_FORK_EPOCH"] <= epoch:
            version = cfg[f"{fork.upper()}_FORK_VERSION"]
    return version


def replay(runner, handler, case, spec):
    """The case's result under ``spec``: True if it matches the post, or, for
    a case without a post, if processing fails as expected."""
    has_post = (case / "post.ssz_snappy").exists()
    try:
        if runner == "fork":
            pre = load(case / "pre.ssz_snappy", heze.BeaconState)
            out = spec.upgrade_to_pq(pre)
        elif runner == "epoch_processing":
            out = load(case / "pre.ssz_snappy", spec.BeaconState)
            getattr(spec, f"process_{handler}")(out)
        elif handler == "slots":
            out = load(case / "pre.ssz_snappy", spec.BeaconState)
            spec.process_slots(out, out.slot + yaml.load((case / "slots.yaml").read_text()))
        else:
            meta = yaml.load((case / "meta.yaml").read_text())
            bls.bls_active = xmss.xmss_active = meta.get("bls_setting", 0) != 2
            out = load(case / "pre.ssz_snappy", spec.BeaconState)
            for i in range(meta["blocks_count"]):
                block = load(case / f"blocks_{i}.ssz_snappy", spec.SignedBeaconBlock)
                spec.state_transition(out, block)
    except Exception:
        return not has_post
    if not has_post:
        return False
    post = load(case / "post.ssz_snappy", spec.BeaconState)
    return out.hash_tree_root() == post.hash_tree_root()


def check(cfg_path):
    """The case's row, or None if outside the checked runners, and whether its
    config sets PQ_FORK_EPOCH to 2^64-1."""
    cfg = yaml.load(cfg_path.read_text())
    is_far = cfg.get("PQ_FORK_EPOCH") == FAR_FUTURE
    case = cfg_path.parent
    runner, handler = case.relative_to(root / preset / "pq").parts[:2]
    if runner not in RUNNERS:
        return None, is_far
    diff = {k: v for k, v in cfg.items() if DEFAULT.get(k) != v}
    has_pre = (case / "pre.ssz_snappy").exists() and (
        runner != "epoch_processing" or hasattr(pq, f"process_{handler}")
    )
    row = {
        "case": "/".join(case.relative_to(root / preset / "pq").parts),
        "diff": diff,
        "pre": has_pre,
    }
    if has_pre:
        spec = spec_with_config_overrides(get_copy_of_spec(pq), diff)[0]
        state_type = heze.BeaconState if runner == "fork" else pq.BeaconState
        pre = load(case / "pre.ssz_snappy", state_type)
        epoch = int(pre.slot) // pq.SLOTS_PER_EPOCH
        version = derived_version(cfg, epoch)
        if runner == "fork":
            target = int.from_bytes(bytes(pq.config.PQ_FORK_VERSION), "big")
            consistent = version == target and cfg["PQ_FORK_EPOCH"] == epoch
        else:
            consistent = version == int.from_bytes(bytes(pre.fork.current_version), "big")
        row["epoch"] = epoch
        row["consistent"] = consistent
        row["with_config"] = replay(runner, handler, case, spec)
        row["without_config"] = replay(runner, handler, case, get_copy_of_spec(pq))
    return row, is_far


paths = sorted((root / preset / "pq").rglob("config.yaml"))
with get_context("fork").Pool(min(64, len(paths))) as pool:
    results = pool.map(check, paths, chunksize=1)
rows = [row for row, _ in results if row is not None]
far = [str(p.parent.relative_to(root / preset / "pq")) for p, (_, f) in zip(paths, results) if f]

print(f"# {preset}: {len(far)} config.yaml with PQ_FORK_EPOCH = 2^64-1")
for path in far:
    print(f"  far: {path}")


def show(diff):
    epochs = {k[: -len("_FORK_EPOCH")]: v for k, v in diff.items() if k.endswith("_FORK_EPOCH")}
    rest = {k: v for k, v in diff.items() if not k.endswith("_FORK_EPOCH")}
    zero = [f for f, v in epochs.items() if v == 0]
    parts = [f"{zero[0]}..{zero[-1]}=0"] if zero else []
    parts += [f"{f}={v}" for f, v in epochs.items() if v != 0]
    return ", ".join(parts + [f"{k}={v}" for k, v in rest.items()])


def interesting(r):
    other = any(not k.endswith("_FORK_EPOCH") for k in r["diff"])
    return other or not r["pre"] or not (r["consistent"] and r["with_config"])


print(f"# {preset}: {len(rows)} fork/epoch_processing/sanity cases with a config.yaml")
print("# listed: those whose config sets a non-fork-epoch key, or that fail a check")
for r in filter(interesting, rows):
    if not r["pre"]:
        print(f"{r['case']} | no pre-state, not replayed | {show(r['diff'])}")
        continue
    print(
        f"{r['case']} | epoch {r['epoch']} | consistent={r['consistent']}"
        f" | with_config={r['with_config']} | without_config={r['without_config']}"
        f" | {show(r['diff'])}"
    )
with_pre = [r for r in rows if r["pre"]]
print(
    f"# {preset} summary: with pre-state {len(with_pre)}, "
    f"consistent {sum(r['consistent'] for r in with_pre)}, "
    f"reproduced with config {sum(r['with_config'] for r in with_pre)}, "
    f"result changes without config {sum(not r['without_config'] for r in with_pre)}"
)
