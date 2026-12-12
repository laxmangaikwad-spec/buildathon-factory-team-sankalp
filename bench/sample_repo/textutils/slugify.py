import re


def slugify(text):
    """Turn text into a lowercase, dash-separated slug."""
    text = re.sub(r"[^a-z0-9]+", "-", text.lower())
    return text.strip("-")
