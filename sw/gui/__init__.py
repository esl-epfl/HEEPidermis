"""Multi-device acquisition and comparison workspace."""

# Tk registers with the X input method (XIM), which GNOME routes through ibus.
# On some setups ibus stalls for a few seconds when a Tk client disconnects,
# leaving the whole desktop unable to type after the GUI closes (keystrokes
# buffer up and then flush at once). Spanish/English typing needs no input
# method — accents come from XKB dead keys, not ibus — so the GUI skips the
# bridge entirely. This must happen before the first tk.Tk() is created, and
# it only affects this process; other applications keep using ibus.
import os

os.environ["XMODIFIERS"] = "@im=none"
