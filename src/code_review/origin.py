"""Whether a pull request is ours. Only ours may ever merge."""

OURS = "ours"
EXTERNAL = "external"


def origin(pr: dict, trusted_logins: set[str], opened_by_service: bool = False) -> str:
    """Classify a GitHub pull request. Anything missing or uncertain is external.

    A branch in the repository itself needs write access to push to, so a fork is never ours.
    """
    try:
        head, base = pr["head"]["repo"]["id"], pr["base"]["repo"]["id"]
        login = pr["user"]["login"].lower()
    except (KeyError, TypeError, AttributeError):  # e.g. a deleted fork has repo: null
        return EXTERNAL
    if head is None or head != base:
        return EXTERNAL
    if opened_by_service or login in {name.lower() for name in trusted_logins}:
        return OURS
    return EXTERNAL
