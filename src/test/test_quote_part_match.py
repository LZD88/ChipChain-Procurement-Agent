from agent.middlewares.business_result import comparison_answer
from agent.policies.part_match import match_parts


def test_model_with_a_similar_prefix_is_not_a_substitute():
    exact = {"model": "AX100", "partCode": "P-1", "manufacturerPartNumber": "AX100-Q", "packageType": "QFN"}
    other = {"model": "AX1000", "partCode": "P-2", "manufacturerPartNumber": "AX100-QX", "packageType": "SOP"}
    for query in ("AX100", "ax100-q", "P-1"):
        selection = match_parts(query, [other, exact])
        assert selection.parts == [exact] and not selection.needs_confirmation
    assert match_parts("AX100", [other]).needs_confirmation


def test_package_conflict_shows_distinguishable_choices_until_confirmed():
    options = [{"model": "AX100", "partCode": "P-" + package, "packageType": package}
               for package in ("QFN", "SOP")]
    match = match_parts("AX100", options)
    assert match.needs_confirmation
    answer = comparison_answer({"recommendedPartId": None, "candidates": options,
                                "hardConstraints": {"requiresPartConfirmation": True}})
    assert all(field in answer for field in ("AX100", "P-QFN", "P-SOP"))
    resolved = match_parts("AX100 QFN", options)
    assert not resolved.needs_confirmation and resolved.parts == options[:1]
