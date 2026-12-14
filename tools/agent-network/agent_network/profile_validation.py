"""Shared agent profile validation for server and interactive clients."""


def validate_agent_name(name: str) -> str:
    name = name.strip()
    if not (1 <= len(name) <= 64) or not all(c.isalnum() or c in "-_." for c in name):
        raise ValueError("Agent name must be 1..64 letters, digits, '.', '-' or '_'")
    return name


MAX_ROLE_LENGTH = 120
MAX_PURPOSE_LENGTH = 1000
MAX_TEAMS = 12


def validate_team_names(teams: list[str] | None) -> list[str]:
    if teams is None:
        return ["default"]
    if not isinstance(teams, list) or not 1 <= len(teams) <= MAX_TEAMS:
        raise ValueError("Specify 1..12 team names")
    result = []
    for team in teams:
        if (not isinstance(team, str) or not 1 <= len(team.strip()) <= 64
                or any(ord(c) < 32 or ord(c) == 127 for c in team)):
            raise ValueError("Team name must be 1..64 printable characters")
        name = team.strip()
        if name.casefold() not in [x.casefold() for x in result]:
            result.append(name)
    return result
