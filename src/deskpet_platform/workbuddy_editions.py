"""WorkBuddy edition identities, settings and pre-edition session discovery."""
from pathlib import Path


EDITIONS = {"workbuddy": ".workbuddy", "workbuddy_ai": ".workbuddy-ai"}
# Older inboxes used "workbuddy" for both editions. Reserve it for legacy records.
EDITION_SOURCES = {"workbuddy": "workbuddy_desktop", "workbuddy_ai": "workbuddy_ai"}


def settings_path(edition):
    return Path.home() / EDITIONS[edition] / "settings.json"


def session_edition(session):
    if not isinstance(session, str) or Path(session).name != session:
        return None
    name = session + ".jsonl"
    matches = [edition for edition in EDITIONS
               if any((project / name).is_file() for project in
                      (settings_path(edition).parent / "projects").glob("*"))]
    return matches[0] if len(matches) == 1 else None
