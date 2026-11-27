"""Synthetic received-prefix recovery; no response reconstruction or provider calls."""

import json

import pytest
from app.integration.received_prefix import complete_prefix_records


def test_only_complete_received_records_survive():
    text = '{"assessments":[{"id":"R1"},{"id":"R2"}],"findings":[{"claim":"A"},{"claim":"trunc'
    records, complete = complete_prefix_records(text)
    assert not complete and records["assessments"]["array_closed"]
    assert not records["findings"]["array_closed"]
    assert len(records["assessments"]["records"]) == 2
    assert len(records["findings"]["records"]) == 1
    for group in records.values():
        for item in group["records"]:
            assert json.loads(text[item["start"] : item["end"]]) == item["record"]


@pytest.mark.parametrize("tail", ['{"id":', '{"id":"bad', '{"id":1,', '{"id":[1,'])
def test_incomplete_records_are_never_closed_or_guessed(tail):
    records, complete = complete_prefix_records('{"assessments":[' + tail)
    assert not complete and not records["assessments"]["records"]


def test_closed_prefix_still_does_not_imply_complete_response():
    records, complete = complete_prefix_records('{"assessments":[{"id":1}]')
    assert not complete and records["assessments"]["array_closed"]
    with pytest.raises(ValueError, match="duplicate"):
        complete_prefix_records('{"assessments":[],"assessments":[]}')
