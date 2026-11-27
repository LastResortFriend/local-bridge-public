from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "lbfast_edits.py"
spec = spec_from_file_location("lbfast_edits", SCRIPT)
assert spec is not None and spec.loader is not None
module = module_from_spec(spec)
spec.loader.exec_module(module)


def test_apply_exact_edits_is_ordered() -> None:
    text, payload = module.apply_exact_edits(
        "alpha beta gamma\n",
        [{"old": "alpha", "new": "one"}, {"old": "one beta", "new": "two"}],
    )
    assert text == "two gamma\n"
    assert payload == len(b"alphaoneone betatwo")


@pytest.mark.parametrize(
    ("text", "old", "matches"),
    [("alpha\n", "missing", 0), ("alpha alpha\n", "alpha", 2)],
)
def test_apply_exact_edits_requires_unique_match(text: str, old: str, matches: int) -> None:
    with pytest.raises(module.EditError, match=rf"found {matches}"):
        module.apply_exact_edits(text, [{"old": old, "new": "new"}])


@pytest.mark.parametrize(
    "edits",
    [
        [],
        [{"old": "", "new": "x"}],
        [{"old": "x", "new": "x"}],
        [{"old": "x"}],
        [{"old": "x", "new": 1}],
    ],
)
def test_apply_exact_edits_rejects_invalid_specs(edits: object) -> None:
    with pytest.raises(module.EditError):
        module.apply_exact_edits("x\n", edits)


def test_apply_exact_edits_enforces_bound() -> None:
    with pytest.raises(module.EditError, match="maximum is 1"):
        module.apply_exact_edits(
            "a b\n",
            [{"old": "a", "new": "A"}, {"old": "b", "new": "B"}],
            max_edits=1,
        )
