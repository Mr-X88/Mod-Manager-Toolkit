"""Vortex must be able to tell the transferred rules of one mod apart."""
from mo2_vortex_bridge.vortex_direct import _rewrite_preserved_rule_reference_id

FIELDS = ("fileMD5", "logicalFileName", "fileExpression", "versionMatch", "repo", "tag")


def _vortex_takes_them_for_equal(left, right):
    """The comparison of Vortex 2.12 (``referenceEqual`` in ``testModReference.ts``)."""
    def id_only(ref):
        return ref.get("id") is not None and len(set(ref) - {"archiveId", "versionMatch", "idHint"}) == 1
    if id_only(left) or id_only(right):
        return left.get("id") == right.get("id")
    return [left.get(field) for field in FIELDS] == [right.get(field) for field in FIELDS]


def test_two_rules_of_a_mod_stay_different_for_vortex():
    rules = [{"type": "after", "reference": {"id": ref, "modRef": ref, "versionMatch": "*", "mvtbTargetProfileMember": True}}
             for ref in ("source-a", "source-b")]
    for rule, key in zip(rules, ("a", "b")):
        _rewrite_preserved_rule_reference_id(rule, key)
    references = [rule["reference"] for rule in rules]
    assert references == [{"id": key, "versionMatch": "*"} for key in ("a", "b")]
    assert not _vortex_takes_them_for_equal(*references)
