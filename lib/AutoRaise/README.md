# AutoRaise, patched for AeroSpace

[AutoRaise](https://github.com/sbmpost/AutoRaise) gives focus follows
mouse (`.config/AutoRaise/config`). `focus-parked-window.patch` stops it
undoing app activations that AeroSpace is about to follow to another
workspace.

## The problem

Clicking a link in Outlook (workspace 1) opens a tab in a Chrome window
on another workspace, but sometimes the workspace does not switch. The
WindowServer log (`log show --predicate 'process == "WindowServer" AND
category == "Focus"'`) shows what happens on 2026-12-09:

    15:05:40.810  LinkRouter front (the http/https handler, bin/link-router)
    15:05:41.091  Chrome front (the short-lived `open -n` instance)
    15:05:41.186  Chrome front (the running Chrome, activating itself)
    15:05:41.382  Outlook front, activated by AutoRaise

AeroSpace then follows Outlook, so workspace 1 stays on screen. Of the
10 link clicks from Outlook in the log (2026-12-08 21:43 to 2026-12-09
15:25), 3 ended like this (15:03, 15:05:40, 15:19), with AutoRaise
activating Outlook 140 to 200 ms after Chrome and Outlook staying in
front. In the other 7, nothing reactivated Outlook. The activating process
was identified by mapping the log's connection ID to a pid with
SkyLight's `SLSConnectionGetPID`.

Chrome's newly focused window is still parked offscreen by AeroSpace,
so the window under the mouse is Outlook's. AutoRaise acts when the
mouse has moved (and repeats for a few ticks after focusing something);
it then sees the focused window differ from the one under the mouse and
focuses the latter. Which of those triggered it in the 3 cases is not
in the log. AutoRaise already ignores parked windows under the mouse,
and pauses after Cmd-Tab, but not after other activations.

## The patch

For one second after any app activation, AutoRaise leaves the focus
alone while the frontmost app's focused window has its centre on no
screen, i.e. is parked on a hidden workspace. After that second it
behaves as before, so switching to an empty workspace, which leaves the
previous window focused but parked, does not disable focus follows
mouse.

It applies to AutoRaise at commit
`cfed9445695d8092a283fa54d9453072978c7262` (5.7) and to 5.8. To build
and install it:

    cd ~/.GIT/3rd-party/AutoRaise
    patch -p0 < ~/.GIT/adamspiers.org/desktop-config/lib/AutoRaise/focus-parked-window.patch
    make build install
    pkill -x AutoRaise; open -gj /Applications/AutoRaise.app

`make build` uses `-DOLD_ACTIVATION_METHOD -DEXPERIMENTAL_FOCUS_FIRST`,
which `focusDelay` in the config needs.
