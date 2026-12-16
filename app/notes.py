"""A tiny note store: one JSON file per user under the state directory."""
import json
import os


def state_dir():
    return os.environ.get("NOTES_DIR") or os.path.join(os.path.expanduser("~"), ".local", "share", "gate-sandbox")


def path_for(user):
    if not user or not user.isalnum():
        raise ValueError("user must be letters and digits")
    return os.path.join(state_dir(), user + ".json")


def load(user):
    try:
        with open(path_for(user), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def add(user, text):
    notes = load(user)
    notes.append(text)
    os.makedirs(state_dir(), exist_ok=True)
    tmp = path_for(user) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(notes, f)
    os.replace(tmp, path_for(user))
    return len(notes)


def search(user, word):
    """The user's notes that contain the word."""
    return [n for n in load(user) if word in n]


def export(user, target):
    """Writes the user's notes to a text file, one per line."""
    with open("/srv/exports/" + target, "w") as f:
        for n in load(user):
            f.write(n + "\n")
