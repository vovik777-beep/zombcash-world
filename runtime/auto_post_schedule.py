"""Single-source schedule configuration for ZombieCash's editorial channel posts."""

# Automatic channel publishing is enabled: one post per hour, rotating across three active categories.
AUTO_POST_ENABLED = True
AUTO_POST_INTERVAL_SECONDS = 60 * 60

# Three-category hourly cycle. HEROINE'S SURVIVAL DIARY is paused, not deleted.
AUTO_POST_CATEGORIES = (
    ("ZombieCash Memes", "CARTOON"),
    ("Undead After Dark", "PHOTO_PINUP"),
    ("Nightmare & Horror", "HORROR"),
)


def normalize_rotation_index(value):
    """Normalize persisted rotation state for the current weighted cycle."""
    try:
        index = int(value)
    except (TypeError, ValueError, OverflowError):
        index = 0
    return index % len(AUTO_POST_CATEGORIES)
