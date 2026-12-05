"""Deterministic tests for the tool retrieval profile."""

from tools.retrieval import tool_retrieval_profile


class _WeatherTool:
    name = "weather_lookup"
    description = "Get current weather."
    parameters_schema = {
        "type": "object",
        "properties": {
            "location": {
                "type": "string",
                "description": "City to inspect.",
            }
        },
    }


def test_profile_contains_name_purpose_and_argument_semantics() -> None:
    profile = tool_retrieval_profile(_WeatherTool())

    assert "weather lookup (weather_lookup)" in profile
    assert "Get current weather" in profile
    assert "Argument location: City to inspect." in profile
