"""Windows PC control for Jarvis: apps, media keys, windows, Chrome tabs,
screen viewing, and a coding agent on a free cloud model (Groq).

Risky actions (closing things, typing, key presses, coding sessions) are never
run directly by the model: they are parked as a pending action and only run
after the user's next message says yes. See ``router.py``.
"""
