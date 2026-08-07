"""Keep pinned sibling Git preconditions actionable and networkless."""

from __future__ import annotations

from pathlib import Path
import re
import unittest


_ROOT = Path("/reviewed-root")
_OPERATOR_GIT = _ROOT / "scripts" / "operator-git.sh"
_MAKEFILE = _ROOT / "Makefile"
_E01_CLOSURE = (
    _ROOT / "models" / "e_01_jvae_nmrexp" / "render_magnet_closure.sh"
)


class OperatorGitPostureTests(unittest.TestCase):
    def test_shared_preflight_owns_actionable_networkless_diagnostics(self) -> None:
        source = _read(_OPERATOR_GIT)

        self.assertIn("require_git_checkout() {", source)
        self.assertIn("require_pinned_git_revision() {", source)
        self.assertIn(
            "This operation is intentionally networkless and will not fetch sibling repositories automatically.",
            source,
        )
        self.assertIn("Fetch the expected branch into that checkout, then retry:", source)
        self.assertIn("fetch --unshallow", source)
        self.assertIn("remote -v", source)
        self.assertIn("printf -v operator_git__checkout_q '%q'", source)
        self.assertRegex(
            source,
            r'cat-file -e "\$operator_git__revision\^\{commit\}" >/dev/null 2>&1',
        )
        self.assertRegex(
            source,
            r'rev-parse --git-dir >/dev/null 2>&1',
        )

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

    def test_external_pinned_consumers_delegate_to_shared_preflight(self) -> None:
        makefile = _read(_MAKEFILE)
        upstream = makefile.split(
            "upstream-contracts/check upstream-contracts/write:", 1
        )[1].split("e01-closure/check e01-closure/write:", 1)[0]
        closure = _read(_E01_CLOSURE)

        self.assertIn(". scripts/operator-git.sh;", upstream)
        self.assertIn(
            "require_pinned_git_revision nmr-api-v1 ",
            upstream,
        )
        self.assertIn(" origin main || exit $$?;", upstream)
        self.assertIn(
            "Missing pins print a copy-pasteable fetch command; checks never fetch automatically.",
            makefile,
        )

        self.assertIn('source "$OPERATOR_GIT"', closure)
        self.assertIn(
            'require_pinned_git_revision magnet "$MAGNET_DIR" "$REVISION" origin main',
            closure,
        )

        raw_commit_probe = re.compile(r"cat-file\s+-e\s+[^\n]*\^\{commit\}")
        self.assertIsNone(raw_commit_probe.search(upstream))
        self.assertIsNone(raw_commit_probe.search(closure))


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
