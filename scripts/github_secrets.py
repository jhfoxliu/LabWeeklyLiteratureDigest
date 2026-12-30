"""Read private prompt inputs mapped by GitHub Actions workflow steps."""
import os


def secret(name: str, *, legacy: str = "", optional: bool = False) -> str:
    # Prevent accidental local use. The workflow's secrets mapping is the trust boundary.
    if any(os.getenv(k) for k in ("FEEDBACK_PRIVATE_KEY", "PREFERENCE_PRIVATE_KEY")):
        raise RuntimeError("Review jobs cannot run with vault credentials")
    if os.getenv("GITHUB_ACTIONS") != "true":
        raise RuntimeError(f"{name} requires GitHub Actions Secrets")
    value = os.getenv(name, "").strip()
    if not value and legacy:
        value = os.getenv(legacy, "").strip()
    if not value and not optional:
        raise RuntimeError(f"Missing required private prompt Secret '{name}'")
    return value


def canary() -> str:
    return secret("LAB_WEEKLY_LITERATURE_DIGEST_CANARY_TOKEN", legacy="CANARY_TOKEN")


def directive() -> str:
    return secret("LAB_WEEKLY_LITERATURE_DIGEST_DEFENSIVE_DIRECTIVE_SECRET",
                  legacy="DEFENSIVE_DIRECTIVE_SECRET")
