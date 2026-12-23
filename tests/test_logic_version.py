import hashlib
from pathlib import Path

from job_tracker.constants import LOGIC_VERSION

ROOT = Path(__file__).resolve().parents[1]

# Update this hash when rules.py changes. Bump LOGIC_VERSION only when cached
# model labels must be recomputed. A post-processing change must keep the version.
# See CONTRIBUTING.md.
_RULES_SHA256 = "32139ad40c3b09dcf6b34fe243cbf851c844c62c8299361032cfa9a96572a441"


def test_rules_hash_reminds_you_to_bump_logic_version():
    digest = hashlib.sha256((ROOT / "job_tracker" / "rules.py").read_bytes()).hexdigest()
    assert digest == _RULES_SHA256, (
        "job_tracker/rules.py changed. Update _RULES_SHA256. "
        "Bump LOGIC_VERSION only when cached labels must be recomputed."
    )
    assert LOGIC_VERSION
