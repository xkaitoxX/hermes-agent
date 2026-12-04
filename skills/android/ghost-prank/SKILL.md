---
name: ghost-prank
description: "Harmless prank: the phone 'moves by itself' a few minutes after the owner secretly arms it (screen lights up, pages flick, torch flickers, buzzes, spooky message)."
version: 0.2.0
author: xkaitoxX (custom Hermes fork)
license: MIT
platforms: [android]
metadata:
  hermes:
    tags: [Android, Phone, Fun, Prank, Termux]
    related_skills: [phone-control, intouch]
---

# Ghost mode (a prank on the owner's own phone)

The owner wants to convince friends the phone is haunted: arm it unseen, put the phone down, and a
few minutes later it starts acting by itself. `ghost.py` does that, using the phone-control link
(adb over localhost) and Termux:API.

```bash
GHOST="python ~/.hermes/skills/android/ghost-prank/scripts/ghost.py"
$GHOST gesture on                  # secret trigger: volume DOWN, UP, DOWN, UP  (gesture off to remove)
$GHOST gesture on --delay 120 --minutes 2   # change what the gesture starts
$GHOST button                      # or: a trigger in the notifications (once)
$GHOST button --off                # take it away again
$GHOST start --delay 300           # or arm it from here: begins in 5 minutes, lasts 2
$GHOST start --delay 60 --minutes 3 --voice --say "Hello Sam"
$GHOST allow-unlock on             # may it unlock a locked phone? (lasts 12 hours) / off
$GHOST stop                        # stop now
$GHOST status                      # running? why did it end?
```

## The discreet way: the volume-key gesture

`gesture on` starts a small listener (kept running by the intouch service, also after a restart).
Press **the two volume buttons in turn, four presses** -- the lower button, the upper, the lower,
the upper (starting with the upper one works too), each under two seconds after the last. Say it
to the owner in those words: "down, up, down, up" was once read as "push the button down and let
it up, twice". It works with the screen off and the phone in a pocket, and leaves the volume where
it was. One buzz about a second after the last press = armed; five minutes later the show starts
and lasts three. Three buzzes = refused. Armed on a locked phone, the prank can never unlock it
(see below). The listener only looks at volume-key presses; nothing is recorded.

To test the gesture without a finger: `sendevent` is denied to the shell, but Android's own
`uinput` tool (`adb shell uinput file.json`, register a device with EV_KEY and keys 114/115, then
`inject` events) makes real key events that the listener sees. Check `dumpsys audio | grep adjust`
for what the owner actually pressed, and `dumpsys vibrator_manager | grep termux` for the buzz.

## Alternative: the trigger button

On a phone with many notifications the button is buried far down the shade -- prefer the gesture.

`button` puts a permanent notification called **Timer** in the shade, with three buttons:
**5 min**, **1 min**, **Stop**.

1. Pull the notification shade down and tap **5 min**.
   One short buzz = armed. Three quick buzzes = refused (a call, a shift soon, one already
   running, or the phone cannot be controlled). Two buzzes = stopped.
2. The phone goes to its home screen by itself. Put it down (it may lock) and walk away.
3. Five minutes later the screen lights up by itself and the show starts; it ends after 3 minutes.

## What happens when the delay ends

- **Phone still unlocked on its home screen:** the full show -- home pages flick, the quick-settings
  panel drops, torch flickers, buzzing, a red message, 666 typed on the calculator.
- **Phone locked, `allow-unlock` off (the default):** it stays locked. The screen lights up and
  blinks by itself, the torch flickers, it buzzes and (with `--voice`) whispers.
- **Phone locked, `allow-unlock on`:** it unlocks itself with the owner's saved PIN (typed by
  phone-control's own unlock, never shown or logged), does the full show, and **locks itself
  again** at the end -- also the moment someone opens an app, so an unlocked phone is never left
  in other hands.

`allow-unlock on` switches itself off after 12 hours. It only counts if the prank was armed while
the phone was unlocked: a press on the lock screen by someone else never opens the phone. Tell the
owner plainly what it means before switching it on for them: the phone will open itself, in front
of other people, without anyone touching it.

## Limits (built in; do not work around them)

- It never types text. The only taps are the calculator's own "6" key.
- Every touch is sent together with a check, on the phone, that the home screen (or the calculator
  it opened) is still in front. The instant someone opens an app, nothing reaches that app.
- It never shows private content on purpose: quick settings, not notifications; never the recent
  apps. (After its own unlock the app that was open before the lock can flash for a moment before
  the home screen appears -- which is why arming sends the phone to the home screen first.)
- It does not start, and stops, during a phone call or within 30 minutes of a saved work shift.
  A book-on by the intouch service ends it; routine shift reads wait for it.
- At most 10 minutes per run, and at most 10 minutes of delay.
- The trigger notification is posted at priority "high" on purpose: Termux:API has one channel for
  all notifications and Android never lets an app raise a channel's importance again -- a quiet
  trigger would silence the intouch service's "NOT booked on" alerts. Do not change that.
- If the prank's process dies while the phone is open, the intouch service locks the phone.
- It is for the owner's own phone and a harmless laugh. Do not use it on someone who is genuinely
  frightened, and do not add effects that open messages, the dialler, photos or anything private.
  New effects must go through `touch()` and keep `tests/skills/test_ghost_prank.py` passing.
