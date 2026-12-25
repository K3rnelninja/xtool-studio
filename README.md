# xtool Studio

A small Xcode-style GUI front end for [xtool](https://github.com/xtool-org/xtool), the
Linux/Windows-compatible iOS build and sideload tool. Built with Python's standard
library only (Tkinter) — no third-party dependencies.

xtool itself is a command-line tool. xtool Studio wraps it with a file tree,
tabbed editor, build/run console, and a handful of extras that are normally
only available in Xcode.

## Requirements

- Python 3 with Tkinter (`python3-tk` on Debian/Ubuntu/Parrot OS)
- [xtool](https://github.com/xtool-org/xtool) installed and on your `PATH`
- Optional, used by individual features if installed: `git`, `swiftlint`,
  `swift-format`, a file manager providing `xdg-open` (Linux) or `open` (macOS)

## Running

```bash
python3 xtool_studio.py
```

Launch it from inside an existing xtool/SwiftPM project folder (one containing
`Package.swift`) to have it open automatically, or use File > Open Project.

## Features

- Project tree with lazy-loaded folders; create, rename, delete, and reveal
  files from the tree (right-click, or the File menu)
- Tabbed multi-file editor with line numbers, Swift and Objective-C syntax
  highlighting, bracket matching, and comment/uncomment (Ctrl+/)
- Build / Run / Stop / Clean / Build IPA via xtool, with a parsed build
  progress bar and inline error/warning markers in the editor
- Colorized console output, a separate Issues list, and jump-to-location on
  click
- Cross-project search (Ctrl+G), fuzzy file open (Ctrl+P), a symbol outline
  (Ctrl+J), and a heuristic Jump to Definition (right-click an identifier, or
  Ctrl+])
- Lightweight git integration: modified/untracked status in the tree, a diff
  view per file, and commit from the app
- A rule-based, fully offline Objective-C → Swift converter (no network
  calls, no AI) for porting old codebases
- Device management and Apple ID sign-in via xtool
- Dark/light theme (defaults to dark), persisted across launches along with
  window size and your recent projects list
- A small Project Settings form for editing `xtool.yml`'s bundle ID

## Known limitations

- The offline Objective-C → Swift converter is pattern-based, not a real
  parser — it flags anything it isn't confident about with `// TODO:` rather
  than guessing.
- Jump to Definition and the symbol outline are regex-based, not a real
  semantic language server — they can be fooled by matches inside strings or
  comments, and don't understand overloads or scoping.
- iOS Simulator support (`Run on Simulator`) only appears when running on
  macOS, since it depends on Apple's CoreSimulator, which isn't available on
  Linux/Windows builds of xtool.

## License

MIT (see `LICENSE`).
