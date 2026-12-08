from types import SimpleNamespace

from kit import schema


def base_values(**over):
    values = {name: None for name in schema.FIELDS}
    values.update(
        patient_name="Test Person",
        date_of_birth="1970-01-01",
        county="Orange",
        housing_status="homeless",
        household="single_adult",
        expected_discharge_date="2026-10-20",
        primary_diagnosis="Cellulitis of left leg",
        mobility="independent",
        adl_independent="yes",
        oxygen="none",
        wound_care="simple",
        iv_therapy="no",
        infection_isolation="no",
        dialysis="no",
        behavioral_risk="none",
        insurance_plan="Sample Health Plan",
        authorization="approved",
    )
    values.update(over)
    return values


def make_extraction(**over):
    data = {
        "page_count": 3,
        "fields": [
            {
                "name": "county",
                "value": "Orange",
                "page": 1,
                "quote": "County: Orange",
                "confidence": "high",
            }
        ],
        "documents": [{"type": "face_sheet", "page": 1}],
        "needs": [{"tag": "benefits", "page": 2, "quote": "no income"}],
        "embedded_instructions": [],
    }
    data.update(over)
    return data


def reply(text, stop_reason="end_turn"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=None,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
    )


class _FakeStream:
    def __init__(self, response):
        self.response = response

    def __enter__(self):
        if isinstance(self.response, Exception):
            raise self.response
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.response


class _FakeMessages:
    def __init__(self, response, stream_response=None):
        self.response = response
        self.stream_response = stream_response
        self.calls = []

    def stream(self, **kwargs):
        """The rule grading call streams; it gets its own canned reply."""
        self.calls.append(kwargs)
        return _FakeStream(self.stream_response or self.response)

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class FakeClient:
    def __init__(self, response, stream_response=None):
        self.beta = SimpleNamespace(messages=_FakeMessages(response, stream_response))
