"""Archive complete SDK-03B journals without rewriting any observations."""

import argparse
import gzip
import hashlib
import json
import shutil
import tempfile
from pathlib import Path


_SERIES = ("main", "secondary", "ablation")


def _hash(path: Path) -> str:
    with path.open("rb") as source:
        digest = hashlib.sha256()
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _check_complete(source: Path, series: str) -> None:
    config = json.loads((source / "manifest.json").read_bytes())["config"]
    arm_field = "variant" if series == "ablation" else "strategy"
    arm_values = config["variants"] if series == "ablation" else config["strategies"]
    expected = {
        (episode, repeat, arm)
        for episode in config["episodes"]
        for repeat in range(config["repeats"])
        for arm in arm_values
    }
    recorded = set()
    with (source / "results.jsonl").open("rb") as observations:
        for line in observations:
            if not line.endswith(b"\n"):
                raise ValueError(f"{source}: incomplete final observation")
            row = json.loads(line)
            key = row["episode_id"], row["repeat"], row[arm_field]
            if key in recorded or key not in expected:
                raise ValueError(f"{source}: duplicate or unexpected observation {key}")
            recorded.add(key)
    if recorded != expected:
        raise ValueError(f"{source}: found {len(recorded)} of {len(expected)} planned observations")


def archive(sources: dict[str, Path], destination: Path) -> None:
    for series, source in sources.items():
        for name in ("manifest.json", "results.jsonl"):
            if not (source / name).is_file():
                raise FileNotFoundError(source / name)
        _check_complete(source, series)

    destination.mkdir(parents=True, exist_ok=True)
    metadata = {}
    for series in _SERIES:
        source = sources[series]
        target = destination / series
        target.mkdir(exist_ok=True)
        journal = source / "results.jsonl"
        output = target / "results.jsonl.gz"
        temporary = None
        try:
            with journal.open("rb") as observations, tempfile.NamedTemporaryFile(dir=target, delete=False) as compressed:
                temporary = Path(compressed.name)
                with gzip.GzipFile(filename="", mode="wb", fileobj=compressed, mtime=0) as writer:
                    shutil.copyfileobj(observations, writer)
            temporary.replace(output)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        shutil.copyfile(source / "manifest.json", target / "manifest.json")
        metadata[series] = {
            "raw_sha256": _hash(journal),
            "gzip_sha256": _hash(output),
            "manifest_sha256": _hash(target / "manifest.json"),
        }
    (destination / "checksums.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n", encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for series in _SERIES:
        parser.add_argument(f"--{series}", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("docs/research/data"))
    options = vars(parser.parse_args())
    archive({series: options[series] for series in _SERIES}, options["output"])


if __name__ == "__main__":
    main()
