"""Keep pinned sibling Git preconditions actionable and networkless."""

from __future__ import annotations

from pathlib import Path
import re
import unittest


_ROOT = Path("/reviewed-root")
_OPERATOR_GIT = _ROOT / "scripts" / "operator-git.sh"
_MAKEFILE = _ROOT / "Makefile"
_MAGNET_CLOSURE = _ROOT / "scripts" / "render-magnet-closure.sh"


class OperatorGitPostureTests(unittest.TestCase):
    def test_shared_preflight_never_fetches(self) -> None:
        source = _read(_OPERATOR_GIT)

        executable_fetches = [
            line
            for line in source.splitlines()
            if re.match(r"^\s*(?:[A-Z_]+\S*=\S+\s+)*git\b.*\bfetch\b", line)
        ]
        self.assertEqual(executable_fetches, [])

    def test_sourced_library_locals_are_namespaced(self) -> None:
        source = _read(_OPERATOR_GIT)
        local_declarations = [
            line.strip()
            for line in source.splitlines()
            if line.lstrip().startswith("local ")
        ]
        self.assertTrue(local_declarations)
        for declaration in local_declarations:
            names = _declared_local_names(declaration)
            with self.subTest(declaration=declaration):
                self.assertTrue(names)
                self.assertTrue(
                    all(name.startswith("operator_git__") for name in names)
                )

    def test_external_revision_consumers_delegate_to_shared_preflight(self) -> None:
        makefile = _read(_MAKEFILE)
        closure = _read(_MAGNET_CLOSURE)

        self.assertIn(". scripts/operator-git.sh;", makefile)
        self.assertIn(
            "require_pinned_git_revision nmr-api-v1 ",
            makefile,
        )
        self.assertIn(
            "require_selected_git_revision nmr-api-v1-candidate ",
            makefile,
        )
        self.assertIn(" origin main;", makefile)

        self.assertIn('source "$OPERATOR_GIT"', closure)
        self.assertIn(
            'require_pinned_git_revision magnet "$MAGNET_DIR" "$REVISION" origin "$FETCH_REF"',
            closure,
        )

        raw_commit_probe = re.compile(r"cat-file\s+-e\s+[^\n]*\^\{commit\}")
        self.assertIsNone(raw_commit_probe.search(makefile))
        self.assertIsNone(raw_commit_probe.search(closure))

    def test_closure_wrappers_own_the_remediation_branch(self) -> None:
        for model, branch in (
            ("e_01_jvae_nmrexp", "main"),
            ("e_02_ch_nmrexp", "main"),
            ("g_01_nmr_forward", "g01-serving-deployment-20261011-c2ydCY"),
        ):
            with self.subTest(model=model):
                wrapper = _ROOT / "models" / model / "render_magnet_closure.sh"
                refs = re.findall(
                    r"^export MAGNET_CLOSURE_FETCH_REF=(.+)$",
                    _read(wrapper),
                    flags=re.MULTILINE,
                )
                self.assertEqual(refs, [branch])


def _declared_local_names(declaration: str) -> tuple[str, ...]:
    # The helper uses only simple local declarations; array typing is expressed
    # by `local -a name=(...)`. Keep this parser intentionally narrow so a new
    # declaration form must be reviewed rather than silently admitted.
    tokens = declaration.split()
    if not tokens or tokens[0] != "local":
        return ()
    index = 1
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 1
    return tuple(token.split("=", 1)[0] for token in tokens[index:])


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
