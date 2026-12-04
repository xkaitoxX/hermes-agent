---
name: ghost-prank
description: "Harmless prank: the phone 'moves by itself' for a couple of minutes (home pages flick, panel drops, torch flickers, buzzes, spooky message)."
version: 0.1.0
author: xkaitoxX (custom Hermes fork)
license: MIT
platforms: [android]
metadata:
  hermes:
    tags: [Android, Phone, Fun, Prank, Termux]
    related_skills: [phone-control, intouch]
---

# Ghost mode (a prank on the owner's own phone)

The owner wants to convince friends the phone is haunted. `ghost.py` makes it act by itself for a
short time, using the phone-control link (adb over localhost) and Termux:API.

```bash
GHOST="python ~/.hermes/skills/android/ghost-prank/scripts/ghost.py"
$GHOST start                       # wakes in 20 s, haunts for 2 minutes
$GHOST start --delay 60 --minutes 3
$GHOST start --voice               # also whispers out loud
$GHOST start --say "Hello Sam"     # your own on-screen message
$GHOST stop                        # stop now
$GHOST status                      # running? why did it end?
$GHOST plan                        # print what it would do, without doing it
```

## How to use it

1. Unlock the phone and leave it on the **home screen**, face up on the table.
2. Run `start` (or ask Hermes: "start ghost mode in 30 seconds").
3. Walk away. After the delay the phone starts flicking between home pages, dropping its
   quick-settings panel, flickering the torch, buzzing, showing a red message and typing 666 on
   the calculator.
4. It ends by itself when the time is up.

To take the phone back early: **open any app** (nothing more is sent to the phone from that
moment), or run `stop`.

## Limits (built in; do not work around them)

- It never types text. The only taps are the calculator's own "6" key.
- Every touch is sent together with a check, on the phone, that the home screen (or the calculator
  it opened) is still in front. The instant someone opens an app, nothing reaches that app.
- It never shows private content: quick settings, not notifications; never the recent apps.
- It never unlocks the phone: a locked phone ends the prank.
- It does not start, and stops, during a phone call or within 30 minutes of a saved work shift.
  A book-on by the intouch service ends it; routine shift reads wait for it.
- At most 10 minutes per run, and at most 10 minutes of delay before it begins.
- It is for the owner's own phone and a harmless laugh. Do not use it on someone who is genuinely
  frightened, and do not add effects that open messages, the dialler, photos or anything private.
  New effects must go through `touch()` and keep `tests/skills/test_ghost_prank.py` passing.
