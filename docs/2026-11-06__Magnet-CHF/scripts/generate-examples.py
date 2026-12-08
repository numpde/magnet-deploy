"""Record seeded ethanol and aspirin decoder paths for the SI listing replay.

Outputs follow nmrexp_snapshot.py: generate-examples/<data>/<run>/<settings>/
beside this script. Each snapshot retains decoder steps and a source manifest.
Use `make -C si examples DOCKER_CONTEXT=<local-context>` to create a snapshot;
`make -C si check/examples DOCKER_CONTEXT=<local-context>` checks the linked one.
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import random

import grimace
from rdkit import Chem, rdBase

PREPARATION_SETTINGS = {"isomericSmiles": False, "kekuleSmiles": False}
DECODER_SETTINGS = {"rootedAtAtom": -1, "canonical": False, "doRandom": True}
MOLECULES = (("Ethanol", "CCO"), ("Aspirin", "CC(=O)Oc1ccccc1C(=O)O"))


def record_path(molecule: Chem.Mol, *, seed: int) -> dict:
    """Save the choices and successor prefix from each actual decoder step."""
    token_rng = random.Random(seed)
    prepared_molecule = grimace.PrepareMol(molecule, **PREPARATION_SETTINGS)

    molecule_decoder = grimace.MolToSmilesDeterminizedDecoder(
        mol=prepared_molecule,
        **PREPARATION_SETTINGS,
        **DECODER_SETTINGS,
    )

    token_steps = []

    while not molecule_decoder.is_terminal:
        token_choices = sorted(molecule_decoder.next_choices, key=lambda token_choice: token_choice.text)
        selected_token = token_rng.choice(token_choices)

        token_steps.append(
            {
                "prefix": molecule_decoder.prefix,
                "choices": [
                    token_choice.text
                    for token_choice in token_choices
                ],
                "selected": selected_token.text,
                "after": selected_token.next_state.prefix,
            }
        )

        molecule_decoder = selected_token.next_state

    return {"seed": seed, "steps": token_steps, "smiles": molecule_decoder.prefix}


def replay_payload() -> dict:
    """Verify molecular identity before publishing either recorded path."""
    molecule_examples = []

    for (molecule_name, smiles) in MOLECULES:
        molecule = Chem.MolFromSmiles(smiles)
        recorded_paths = [record_path(molecule, seed=seed) for seed in (4, 1)]

        for recorded_path in recorded_paths:
            reconstructed_molecule = Chem.MolFromSmiles(recorded_path["smiles"])

            if not (
                (reconstructed_molecule is not None) and
                (Chem.MolToSmiles(reconstructed_molecule) == Chem.MolToSmiles(molecule))
            ):
                raise ValueError(
                    f"Cannot record the {molecule_name} replay with seed {recorded_path['seed']}: "
                    f"the completed SMILES does not reconstruct the input molecule."
                )

        molecule_examples.append({"name": molecule_name, "input": smiles, "paths": recorded_paths})

    return {
        "grimace_version": version("grimace-py"),
        "rdkit_version": rdBase.rdkitVersion,
        "settings": PREPARATION_SETTINGS | DECODER_SETTINGS,
        "examples": molecule_examples,
    }


def main() -> None:
    """Create a provenance-bound snapshot, or verify one without writing files."""
    argument_parser = argparse.ArgumentParser(description=__doc__)

    argument_parser.add_argument("--check", type=Path, help="Check an existing replay data file without writing.")
    replay_options = argument_parser.parse_args()
    example_payload = replay_payload()

    replay_source = (
        "// Recorded by scripts/generate-examples.py; see the adjacent manifest.json.\n"
        "const serializationExamples = "
        + json.dumps(example_payload, ensure_ascii=True, indent=2, sort_keys=True)
        + ";\n"
    )

    runner_image_id = os.environ["EXAMPLE_RUNNER_IMAGE_ID"]
    script_path = Path(__file__).resolve()
    script_sha256 = hashlib.sha256(script_path.read_bytes()).hexdigest()
    replay_sha256 = hashlib.sha256(replay_source.encode()).hexdigest()

    if replay_options.check is not None:
        replay_file = replay_options.check
        snapshot_manifest = json.loads(replay_file.with_name("manifest.json").read_text(encoding="utf-8"))

        if not (
            (replay_file.read_text(encoding="utf-8") == replay_source) and
            (snapshot_manifest["script"]["sha256"] == script_sha256) and
            (snapshot_manifest["runner_image_id"] == runner_image_id) and
            (snapshot_manifest["outputs"]["serialization-data.js"]["sha256"] == replay_sha256)
        ):
            raise ValueError(
                "Cannot verify the linked SI replay snapshot: its decoder steps, source hashes or runner image "
                "differ from the current generator. Generate and link a new snapshot before publishing."
            )

        print("Linked SI replay snapshot reproduces exactly; no files changed.")

        return

    git_commit = os.environ["EXAMPLE_GIT_COMMIT"]
    tracked_dirty = (os.environ["EXAMPLE_GIT_DIRTY"] == "1")
    created_at = datetime.now(UTC)
    data_slug = f"data=ethanol-aspirin__grimace={example_payload['grimace_version']}__rdkit={rdBase.rdkitVersion}"
    run_slug = f"{created_at:%Y%m%d-%H%M%S}__git={git_commit[:10]}__dirty={int(tracked_dirty)}"
    snapshot_dir = script_path.with_suffix("") / data_slug / run_slug / "phase=serialization__seeds=4-1__stereo=off"

    snapshot_dir.mkdir(parents=True, exist_ok=False)
    (snapshot_dir / "serialization-data.js").write_text(replay_source, encoding="utf-8")

    snapshot_manifest = {
        "created_at_utc": created_at.isoformat(),
        "git": {"commit": git_commit, "tracked_dirty": tracked_dirty},
        "runner_image_id": runner_image_id,
        "script": {"path": "scripts/generate-examples.py", "sha256": script_sha256},
        "outputs": {"serialization-data.js": {"sha256": replay_sha256, "bytes": len(replay_source.encode())}},
    }

    (snapshot_dir / "manifest.json").write_text(
        json.dumps(snapshot_manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )

    print(f"snapshot={snapshot_dir}")


if __name__ == "__main__":
    main()
