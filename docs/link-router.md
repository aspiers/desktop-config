# link-router: open links in the right Chrome profile

Chrome opens links from other apps in whichever profile was used last.
link-router is set as the default browser instead.  It opens each link
in the Chrome profile its rules give, and asks about links that match
no rule.

## Rules

The rules live in `~/.config/link-router/rules.yaml`, outside this
public repository, as they name the sites in use.  Adam keeps his in a
private `desktop-config-private` repository, linked into `~/.config`
like this one.  Start from
[`rules.example.yaml`](../.local/lib/link-router/rules.example.yaml).

Both versions share the file.  It lists the profiles to offer, each
with a label and Chrome's folder for it (`dir`, as on
`chrome://version`), then the rules, first match wins.  Its header
comments describe the patterns.  Running `link-router` (or
`link-router.ps1`) with no link opens the file for editing.

A link matching no rule brings up a picker.  Choosing a profile opens
the link there once.  Adding a rule appends it to the rules file,
behind any symlink, so it shows up in `git diff` in the private
repository and travels to the other machines from there.

## Wrapped links

Teams, Outlook and Slack send links through redirectors of their own,
so a rule for the real site would never match.  On macOS, unwrap hooks
dig out the link inside, which the rules then see; the wrapped link is
still what opens.  The hooks work like `~/.url_handler.d`: each is a
Bash file, sourced with the link as `$1`, which it changes with
`set --`, returning 0 to skip the rest.  `link-router` runs those in
[`.local/lib/link-router/unwrap.d`](../.local/lib/link-router/unwrap.d)
and in `~/.config/link-router/unwrap.d`, all in order of file name,
and runs them again while they change the link, as wrappers can nest.
Hooks can use `url_host` and `url_param` from the script.  The Windows
version unwraps nothing yet.

## macOS

- `bin/link-router` (Bash 3.2) matches, asks and opens.  The pickers
  are `osascript` dialogs, the only kind a shell script can show
  without extra software.
- `.local/lib/link-router/install-macos` builds
  `~/Applications/LinkRouter.app` and offers to make it the default
  browser.  The app is an `osacompile` applet, because macOS delivers
  links to apps as Apple Events, which a shell script cannot receive.
  It asks `~/bin/link-router --route` to open each link, and shows the
  picker itself when no rule matches: one panel with a button per
  profile (⌘1, ⌘2, …), then an "Always use it for links matching" box
  (⌘R) with the pattern to save; Esc cancels.  A dialog shown by
  osascript from the script took over 2s and often did not get the
  keyboard focus; the app is up front in about 0.3s.  It is one panel,
  not a series of dialogs, because AeroSpace moves the focus elsewhere
  whenever a window closes, so a second dialog lost the keyboard.  The
  script still does the matching, opening and rule-writing, so only
  changes to the picker need a rebuild.
- A profile can name another browser with `app:` (`app_mac:` to
  override it on macOS), with a `dir` for Chromium browsers such as
  Brave, or without one to open the browser as it is.  One whose app is
  not in `/Applications` or `~/Applications` is not offered.
- After the profiles, the picker offers Safari, Firefox and Brave when
  installed, unless a profile already has that id or app, or it is the
  browser in `LINK_ROUTER_CHROME`.  Rules send links to them with
  `profile: safari`, `firefox` or `brave`.  `other_browsers: false` in
  the rules file turns this off.  The Windows version knows neither
  `app:` nor these ids yet, and opens every profile in Chrome.
- The app stays open, hidden, and a LaunchAgent
  (`~/Library/LaunchAgents/org.adamspiers.LinkRouter.plist`) starts it
  at login.  Launching it for each link took about 1s warm, and several
  seconds cold, mostly AppleScriptObjC loading AppKit's bridging;
  running already, it shows the picker in about 0.1s.  The installer
  restarts it, so a rebuild takes effect at once.  `--uninstall`
  removes the app and the LaunchAgent.
- Run from a terminal, `link-router URL` shows an older picker, as a
  series of osascript dialogs.
- Errors, from the script or the app, go to
  `~/Library/Logs/link-router.log`.

Needs `yq` (and `defaultbrowser` to set the default from the command
line); the installer gets both from Homebrew.

## Windows

- `.local/lib/link-router/windows/link-router.ps1` (Windows PowerShell
  5.1) does the same, with a WinForms picker.  Nothing is stowed on
  Windows, so it reads the rules from a `desktop-config-private`
  checkout beside this one, or from `LINK_ROUTER_RULES`.
- `install.ps1` in the same folder registers it as a browser for the
  current user and opens Settings at Default apps, where Windows insists
  the default is chosen by hand.  `-Uninstall` removes it.
- Errors go to `%LOCALAPPDATA%\link-router\link-router.log`.

Needs `yq` (`winget install MikeFarah.yq`); the installer gets it.

## Tests

`bin/test-link-router` and `windows/test-link-router.ps1` check the
matching and the picker's outcomes, with the dialogs replaced by canned
answers.  Both run on Linux too.  Keep `matches()` in the Bash script
and `Test-Match` in the PowerShell one in step.
