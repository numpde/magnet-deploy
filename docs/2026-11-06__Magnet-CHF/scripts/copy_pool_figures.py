"""Copy the latest completed pool-presence PDFs into the manuscript with provenance.

Selection uses recorded completion times, not filesystem mtimes. A corrupt
selected result fails the copy; it is never replaced by an older result.
"""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory


def figure_files(source: Path, output: Path) -> dict[str, bytes]:
    """Validate all four sources before returning their PDFs and provenance bytes."""
    files = {}
    provenance = {"source_root": os.path.relpath(source, output), "figures": {}}
    prediction_manifests = set()
    for family, basename in (("pool_presence", "pool-presence"), ("pool_presence_by_size", "pool-presence-by-size")):
        for K in (10, 64):
            candidates = []
            pattern = f"{family}/data=*/*__dirty=0/phase=test__K={K}/manifest.json"
            for path in source.glob(pattern):
                raw = path.read_bytes()
                try:
                    manifest = json.loads(raw)
                except json.JSONDecodeError as error:
                    raise ValueError(f"Cannot select pool-presence figures: malformed manifest {path}.") from error
                try:
                    if manifest["status"] == "complete":
                        candidates.append((manifest["completed_at_utc"], path, raw, manifest))
                except (KeyError, TypeError) as error:
                    raise ValueError(f"Cannot select pool-presence figures: {path} lacks the required completion metadata.") from error
            if not candidates:
                raise FileNotFoundError(f"Cannot copy pool-presence figures: no completed clean result matches {source / pattern}.")

            _, path, raw, manifest = max(candidates, key=lambda item: (item[0], str(item[1])))
            try:
                matches = ((manifest["kind"] == "analysis") and (manifest["metadata"]["K"] == K)
                           and (manifest["settings"]["figure"]["name"] == family) and (manifest["git"]["tracked_dirty"] is False))
                expected = manifest["files"][f"{family}.pdf"]["sha256"]
                source_commit = manifest["git"]["commit"]
                prediction_manifest = manifest["inputs"]["manifest.json"]["sha256"]
            except (KeyError, TypeError) as error:
                raise ValueError(f"Cannot copy {family}, K={K}: {path} lacks the required figure metadata or provenance.") from error
            if not matches:
                raise ValueError(f"Cannot copy pool-presence figures: {path} does not describe the requested clean {family}, K={K} result.")
            pdf = path.parent / f"{family}.pdf"
            try:
                content = pdf.read_bytes()
            except FileNotFoundError as error:
                raise FileNotFoundError(f"Cannot copy {family}, K={K}: the PDF selected by {path} is missing.") from error
            actual = sha256(content).hexdigest()
            if actual != expected:
                raise ValueError(f"Cannot copy pool-presence figures: {pdf} differs from its manifest; {expected=}, {actual=}.")

            name = f"{basename}-k{K}.pdf"
            files[name] = content
            provenance["figures"][name] = {
                "source_manifest": str(path.relative_to(source)),
                "manifest_sha256": sha256(raw).hexdigest(),
                "source_commit": source_commit,
                "completed_at_utc": manifest["completed_at_utc"],
                "sha256": actual,
            }
            prediction_manifests.add(prediction_manifest)

    if len(prediction_manifests) != 1:
        raise ValueError("Cannot copy pool-presence figures: the latest panels use different saved prediction artifacts; regenerate the panels from one comparison.")
    provenance["prediction_manifest_sha256"] = prediction_manifests.pop()
    files["pool-presence.provenance.json"] = (json.dumps(provenance, indent=2, sort_keys=True) + "\n").encode()
    return files


def copy_figures(source: Path, output: Path, *, check: bool) -> None:
    """Refresh only owned files, or check their exact bytes without writing anything."""
    files = figure_files(source, output)
    if check:
        for name, content in files.items():
            path = output / name
            if not path.is_file() or path.read_bytes() != content:
                raise ValueError(f"Cannot verify manuscript figures: {path} is missing or stale; run make figures.")
        print(f"Verified four pool-presence figures and provenance in {output}.")
        return

    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".pool-presence-", dir=output) as temporary:
        staging = Path(temporary)
        for name, content in files.items():
            (staging / name).write_bytes(content)
        # Replace provenance after the PDFs; unchanged copies retain their mtimes.
        for name, content in files.items():
            path = output / name
            if not path.is_file() or path.read_bytes() != content:
                (staging / name).replace(path)
    print(f"Four pool-presence figures and provenance are current in {output}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--magnet-dir", required=True, type=Path)
    parser.add_argument("--check", action="store_true", help="Verify current copies without writing files.")
    args = parser.parse_args()
    source = args.magnet_dir.resolve() / "src/magnet/stairway/e_02_ch_nmrexp/analysis/results/visualize"
    copy_figures(source, Path(__file__).resolve().parents[1] / "figures", check=args.check)


if __name__ == "__main__":
    main()
