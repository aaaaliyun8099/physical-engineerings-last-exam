"""Per-request relay output budget shared by the WSL launcher and the sealed Pi runtime.

The GLM-5.4 service supports up to 128K output tokens. The local relay allows
32768, including reasoning. Pi must plan tool calls against that smaller limit.
"""

RELAY_OUTPUT_TOKENS = 32768


def thinking_level(provider_name: str, model: str) -> str:
    return "high" if (provider_name, model) == ("model", "glm-5.4") else "max"
