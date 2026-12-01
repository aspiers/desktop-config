# choose, built from source for mac-jump

`bin/mac-jump`'s pickers use [choose](https://github.com/chipsenkbeil/choose)
built from source, as the Homebrew release lacks `-W` (match whole words).
mac-jump compiles `~/.local/src/choose` with clang on first use.

To set that source up: copy `SDAppDelegate.m`, `Info.plist` and
`fakedata.h` from choose at commit `8e83b711b1ad377ea58aa4ac8034e5c5e4310c33`
into `~/.local/src/choose`, then apply the local changes here:

    patch -d ~/.local/src/choose -p0 < ctrl-k-u.patch

- `ctrl-k-u.patch`: Ctrl+K deletes to the end of the query and Ctrl+U to
  its start, as in readline and Emacs, instead of Ctrl+K moving the
  selection up (Ctrl+P still does).
