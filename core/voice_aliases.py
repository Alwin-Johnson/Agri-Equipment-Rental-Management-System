def split_aliases(value: str) -> list[str]:
    """Read the alternative spellings entered in the owner settings."""
    return [alias.strip() for alias in value.splitlines() if alias.strip()]
