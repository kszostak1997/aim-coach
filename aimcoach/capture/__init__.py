"""Passive input capture.

Anti-cheat rule: capture only ever *listens* (Windows Raw Input with RIDEV_INPUTSINK) and reads
desktop state (foreground window, cursor visibility). It never opens, reads, hooks or injects
into the game process, never draws overlays and never sends input.
"""
