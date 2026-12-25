#!/usr/bin/env python3
"""xtool Studio: a small Xcode-style front end for xtool (Tk only)."""

import json
import os
import queue
import re
import shutil
import signal
import sys
import subprocess
import threading
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, simpledialog, ttk

IS_MACOS = sys.platform == "darwin"

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
DIAGNOSTIC = re.compile(r"^(/.+?\.swift):(\d+):(\d+): (error|warning): (.*)")
XTOOL_DIAGNOSTIC = re.compile(r"^(error|warning): (/.+?\.swift):(\d+):(\d+):? (.*)")
CONSOLE_LEVEL = re.compile(r"\b(error|warning):")
OBJC = re.compile(r"^[ \t]*(#import|#include|@interface|@implementation)\b", re.M)
MISSING = re.compile(r"cannot find (?:type )?'(\w+)' in scope")
IMPORTS = {
    "SwiftUI": "View Text Button VStack HStack ZStack Color Image List State Binding",
    "Foundation": "URL Data Date UUID FileManager Bundle Timer Thread NSLock NSString",
    "UIKit": "UIColor UIImage UIDevice UIApplication UIScreen UIViewController UIView",
    "Darwin": "mach_task_self_ mach_port_t kern_return_t KERN_SUCCESS pthread_t "
              "pthread_create pthread_join usleep sleep sysctl",
    "os": "OSAllocatedUnfairLock Logger os_log",
}
DEVICE = re.compile(r"^(.*) \[(.*)\]: (\S+)$")
SKIP_DIRS = {".build", ".git", ".swiftpm", "xtool"}
KEYWORDS = (
    "actor|as|async|await|break|case|catch|class|continue|default|defer|do|else|"
    "enum|extension|false|for|func|guard|if|import|in|init|inout|internal|is|let|"
    "nil|private|protocol|public|repeat|return|self|some|static|struct|super|"
    "switch|throw|throws|true|try|var|where|while"
)
OBJC_KEYWORDS = (
    "auto|break|case|char|const|continue|default|do|double|else|enum|extern|"
    "float|for|goto|if|inline|int|long|nil|NULL|register|return|self|short|"
    "signed|sizeof|static|struct|super|switch|typedef|union|unsigned|void|"
    "volatile|while|BOOL|YES|NO|instancetype|id|IBOutlet|IBAction|SEL|Class|"
    "nonatomic|atomic|strong|weak|assign|copy|retain|readonly|readwrite"
)


def _token_pattern(keywords):
    return re.compile(
        r"(?P<comment>//[^\n]*|/\*.*?\*/)"
        r'|(?P<string>"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*")'
        r"|(?P<keyword>\b(?:" + keywords + r")\b)"
        r"|(?P<attribute>@\w+)"
        r"|(?P<type>\b[A-Z]\w*)"
        r"|(?P<number>\b\d+(?:\.\d+)?\b)",
        re.S | re.M,
    )


TOKENS = _token_pattern(KEYWORDS)
OBJC_TOKENS = _token_pattern(OBJC_KEYWORDS)
TOKEN_PATTERNS = {".swift": TOKENS, ".m": OBJC_TOKENS, ".mm": OBJC_TOKENS, ".h": OBJC_TOKENS}


def tokens_for_path(path):
    """Which token pattern highlights this file, if any. A plain function so
    it's testable on its own, without a real Tk widget behind it."""
    return TOKEN_PATTERNS.get(os.path.splitext(path)[1])


SYMBOL_PATTERN = re.compile(
    r'^[ \t]*(?:@\w+\s+)*(?:(?:public|private|internal|fileprivate|open|static|'
    r'final)\s+)*(func|struct|class|enum|protocol|extension)\s+(\w+)')


CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".xtool_studio.json")


def load_config():
    """Settings remembered across launches: theme, window size, last
    project, and a small recent-projects list. Best-effort - a missing or
    corrupt file just means defaults, never a crash."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("dark", True)
    data.setdefault("project", None)
    data.setdefault("geometry", "1100x720")
    data.setdefault("recent", [])
    return data


def save_config(data):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
    except OSError:
        pass


def toggle_comment_lines(lines):
    """Pure line-level //-comment toggle, testable without Tk. All
    non-blank lines commented -> uncomment them all; otherwise comment
    every non-blank line. Blank lines are left alone either way."""
    non_blank = [line for line in lines if line.strip()]
    all_commented = bool(non_blank) and all(
        line.lstrip().startswith("//") for line in non_blank)
    result = []
    for line in lines:
        if not line.strip():
            result.append(line)
        elif all_commented:
            stripped = line.lstrip()
            indent = line[:len(line) - len(stripped)]
            body = stripped[3:] if stripped.startswith("// ") else stripped[2:]
            result.append(indent + body)
        else:
            indent = line[:len(line) - len(line.lstrip())]
            result.append(f"{indent}// {line.lstrip()}")
    return result


BRACKET_PAIRS = {"(": ")", "[": "]", "{": "}"}
BRACKET_PAIRS_REV = {v: k for k, v in BRACKET_PAIRS.items()}


def find_matching_bracket(text, offset):
    """Given full file text and a 0-based char offset pointing AT a bracket
    character, return the offset of its match, or None. Pure string
    scanning - like the symbol finder above, it doesn't know about string
    or comment contents, so a bracket character inside either can confuse
    it. Testable on its own, no Tk involved."""
    if offset < 0 or offset >= len(text):
        return None
    char = text[offset]
    if char in BRACKET_PAIRS:
        target, depth = BRACKET_PAIRS[char], 0
        for i in range(offset, len(text)):
            if text[i] == char:
                depth += 1
            elif text[i] == target:
                depth -= 1
                if depth == 0:
                    return i
        return None
    if char in BRACKET_PAIRS_REV:
        opener, depth = BRACKET_PAIRS_REV[char], 0
        for i in range(offset, -1, -1):
            if text[i] == char:
                depth += 1
            elif text[i] == opener:
                depth -= 1
                if depth == 0:
                    return i
        return None
    return None


def find_symbols(code):
    """(line_number, kind, name) for each func/struct/class/enum/protocol/
    extension declaration. Regex-based, not real parsing, so it can be
    fooled by one inside a string or comment - same honest tradeoff as the
    syntax highlighter above."""
    symbols = []
    for number, text in enumerate(code.splitlines(), 1):
        match = SYMBOL_PATTERN.match(text)
        if match:
            symbols.append((number, match.group(1), match.group(2)))
    return symbols
# [^\n]* keeps a // comment on one line even with re.S.
TAG_NAMES = ("comment", "string", "keyword", "attribute", "type", "number")
PALETTES = {
    "light": {
        "ui": {"bg": "#ececec", "fg": "#000000", "button": "#e1e1e1",
               "button_active": "#d0d0d0", "field": "#ffffff",
               "tab": "#dcdcdc", "tab_selected": "#ffffff"},
        "text_bg": "#ffffff", "text_fg": "#000000", "insert": "#000000",
        "gutter_bg": "#eeeeee", "gutter_fg": "#777777",
        "jump": "#ffe9a8", "found": "#bcd8ff",
        "console_error": "#c41a16", "console_warning": "#9a6300",
        "error_mark": "#c41a16", "warning_mark": "#9a6300",
        "git_modified": "#0b5fff", "git_untracked": "#1a7f37",
        "bracket_match": "#c9c9c9",
        "colors": {"comment": "#5d8a4e", "string": "#c41a16", "keyword": "#9b2393",
                   "attribute": "#643820", "type": "#0b4f79", "number": "#1c00cf"},
    },
    "dark": {
        "ui": {"bg": "#2b2b2b", "fg": "#d4d4d4", "button": "#3c3c3c",
               "button_active": "#505050", "field": "#1e1e1e",
               "tab": "#333333", "tab_selected": "#1e1e1e"},
        "text_bg": "#1e1e1e", "text_fg": "#d4d4d4", "insert": "#ffffff",
        "gutter_bg": "#252526", "gutter_fg": "#6e7681",
        "jump": "#5a4a1a", "found": "#204060",
        "console_error": "#ff6b6b", "console_warning": "#e3b341",
        "error_mark": "#ff6b6b", "warning_mark": "#e3b341",
        "git_modified": "#58a6ff", "git_untracked": "#3fb950",
        "bracket_match": "#474747",
        "colors": {"comment": "#7f8c98", "string": "#fc6a5d", "keyword": "#fc5fa3",
                   "attribute": "#b3812f", "type": "#5dd8ff", "number": "#d0bf69"},
    },
}



# ---- offline, rule-based Objective-C -> Swift converter -------------------
# Pattern substitutions only; no network access, no model calls. It handles
# common, mechanical constructs and leaves anything it can't confidently
# translate as a commented-out TODO for a person to finish by hand.

_OBJC_IMPORT = re.compile(r'^[ \t]*#(?:import|include)\s*[<"].*?[>"][ \t]*\n?', re.M)
_INTERFACE_END = re.compile(r'^[ \t]*@(?:interface|implementation)\b.*\n|^[ \t]*@end\b.*\n', re.M)
_OBJC_STRING = re.compile(r'@"((?:\\.|[^"\\])*)"')
_NSLOG_CALL = re.compile(r'\bNSLog\(')
_STATIC_SCALAR = re.compile(
    r'^([ \t]*)static\s+volatile\s+BOOL\s+(\w+)\s*=\s*(YES|NO)\s*;[ \t]*$', re.M)
_SIMPLE_TYPES = {
    r'\bNSInteger\b': 'Int', r'\bNSUInteger\b': 'UInt',
    r'\bNSString\s*\*': 'String', r'\bNSMutableString\s*\*': 'String',
    r'\bNSArray\s*\*': '[Any]', r'\bNSMutableArray\s*\*': '[Any]',
    r'\bNSDictionary\s*\*': '[AnyHashable: Any]',
    r'\bNSMutableDictionary\s*\*': '[AnyHashable: Any]',
    r'\bid\b': 'Any', r'\bBOOL\b': 'Bool',
    r'\bYES\b': 'true', r'\bNO\b': 'false',
}
# A line still "looks like" unconverted Objective-C if any of these remain.
_STILL_OBJC = re.compile(
    r'@(?:interface|implementation|end|property|selector|synthesize)\b'
    r'|^[ \t]*[-+]\s*\([\w *]+\)'   # - (void)foo: / + (id)bar
    r'|\[[A-Za-z_][\w.]*\s+\w'      # [receiver message:...]
    r'|\*\s*\)\s*\w'                # a leftover pointer cast
)


_METHOD_SIG = re.compile(
    r'^(?P<indent>[ \t]*)(?P<kind>[-+])\s*\((?P<ret>[^)]+)\)\s*'
    r'(?P<sel>[\w:() *]+?)\s*(?P<brace>\{)?\s*$')
_KEYWORD_PARAM = re.compile(r'(\w+):\s*\(([^)]+)\)\s*(\w+)')
_PROPERTY = re.compile(
    r'^([ \t]*)@property\s*(?:\(([^)]*)\))?\s*([\w ]+?\**)\s*(\w+)\s*;?\s*$')
_ZERO_ARG_SEND = re.compile(r'\[(?!weak\b|unowned\b|strong\b)(\w+)\s+(\w+)\]')
_ONE_ARG_SEND = re.compile(r'\[(\w+)\s+(\w+):\s*([\w."\']+)\]')


def _map_type(raw):
    raw = raw.strip()
    for pattern, replacement in _SIMPLE_TYPES.items():
        raw = re.sub(pattern, replacement, raw)
    return raw.strip().rstrip('*').strip() or raw


def _convert_method_signature(line):
    match = _METHOD_SIG.match(line)
    if not match:
        return None
    indent, kind, ret, sel, brace = match.group(
        'indent', 'kind', 'ret', 'sel', 'brace')
    ret = _map_type(ret)
    prefix = 'static ' if kind == '+' else ''
    params = _KEYWORD_PARAM.findall(sel)
    # Only trust this as a keyword-param method if the whole selector is
    # made up of "label:(type)name" pieces, with nothing left over.
    if params and _KEYWORD_PARAM.sub('', sel).strip() == '':
        args = []
        for i, (keyword, ptype, pname) in enumerate(params):
            ptype = _map_type(ptype)
            args.append(f'{pname}: {ptype}' if i == 0 else f'{keyword} {pname}: {ptype}')
        signature = f"{indent}{prefix}func {params[0][0]}({', '.join(args)})"
    elif re.fullmatch(r'\w+', sel):
        signature = f"{indent}{prefix}func {sel}()"
    else:
        return None
    if ret not in ('void', 'Void'):
        signature += f' -> {ret}'
    if brace:
        signature += ' {'
    return signature


def _convert_property(line):
    match = _PROPERTY.match(line)
    if not match:
        return None
    indent, attrs, raw_type, name = match.groups()
    attrs = (attrs or '').split(',')
    attrs = [a.strip() for a in attrs]
    swift_type = _map_type(raw_type)
    is_object = raw_type.strip().endswith('*') or swift_type in (
        'String', '[Any]', '[AnyHashable: Any]', 'Any')
    optional = '?' if (is_object and 'nonnull' not in attrs) else ''
    keyword = 'let' if 'readonly' in attrs else 'var'
    return f"{indent}{keyword} {name}: {swift_type}{optional}"


def _convert_message_send(line):
    def one_arg(match):
        receiver, selector, arg = match.groups()
        return f'{receiver}.{selector}({arg})'
    line = _ONE_ARG_SEND.sub(one_arg, line)
    line = _ZERO_ARG_SEND.sub(lambda m: f'{m.group(1)}.{m.group(2)}()', line)
    return line


def objc_to_swift(code):
    """Best-effort, offline Objective-C -> Swift text transform.

    Returns (swift_text, todo_count). Nothing here calls out to the network
    or to any AI model - it is pure text substitution, now with limited
    support for method signatures, @property lines and simple message sends.
    """
    code = _OBJC_IMPORT.sub('', code)
    code = _INTERFACE_END.sub('', code)

    # Structured, line-shaped constructs are parsed from the ORIGINAL text
    # first: each parser pulls its own type/name apart and calls _map_type
    # itself. Running the blanket token substitution below before this would
    # corrupt them (e.g. "NSString *name" -> "Stringname", no boundary left
    # between the mapped type and the following identifier).
    structured, todo_count = [], 0
    for line in code.splitlines():
        converted = _convert_property(line)
        if converted is None:
            converted = _convert_method_signature(line)
        if converted is None:
            converted = _convert_message_send(line) if ('[' in line and ']' in line) else line
        if _STILL_OBJC.search(converted):
            structured.append(f"// TODO: convert by hand - {line.strip()}")
            structured.append(f"// {line}")
            todo_count += 1
        else:
            structured.append(converted)
    code = "\n".join(structured)

    # Now the blanket, whole-text passes: plain C/ObjC statements that
    # weren't one of the structured shapes above still need these.
    # _OBJC_STRING must run BEFORE the NSLog rename: a format string like
    # "%@" ends with a literal '@"' once it becomes a plain Swift string,
    # and converting string literals first (while '@"' only ever means a
    # real Objective-C string in this text) stops that from being
    # mistaken for the start of another one later in the file.
    code = _OBJC_STRING.sub(lambda m: f'"{m.group(1)}"', code)
    code = _NSLOG_CALL.sub('print(', code)
    code = _STATIC_SCALAR.sub(
        lambda m: f'{m.group(1)}var {m.group(2)} = {"true" if m.group(3) == "YES" else "false"}',
        code)
    for pattern, replacement in _SIMPLE_TYPES.items():
        code = re.sub(pattern, replacement, code)
    code = re.sub(r';[ \t]*$', '', code, flags=re.M)
    result = code + "\n"

    needed = sorted(m for name, syms in IMPORTS.items() for m in [name]
                    if any(re.search(rf"\b{re.escape(sym)}\b", result)
                           for sym in syms.split())
                    and not re.search(rf"^import {name}\b", result, re.M))
    if needed:
        result = "".join(f"import {m}\n" for m in needed) + "\n" + result
    return result, todo_count


PROGRESS = re.compile(r"\[(\d+)\s*/\s*(\d+)\]")


def parse_progress(line):
    """Pick a `[done / total]`-style progress count out of one line of
    xtool's build output, if there is one. The exact format isn't verified
    against every xtool version, so a line that doesn't match just means no
    progress update this line - never an error."""
    match = PROGRESS.search(line)
    if not match:
        return None
    done, total = int(match.group(1)), int(match.group(2))
    if total <= 0 or done < 0:
        return None
    return done, total


def find_definition(project, skip_dirs, name):
    """Search every .swift file under `project` for a func/struct/class/enum/
    protocol/extension declaration named `name`. A heuristic "jump to
    definition" built on the same regex symbol finder as Show Symbols, not a
    real semantic lookup - so it can be fooled the same way (a match inside
    a string or comment), and it has no notion of overloads or scoping.
    Returns a list of (path, row); usually 0 or 1 entries, sometimes more."""
    results = []
    for folder, dirs, files in os.walk(project):
        dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".")]
        for filename in files:
            if not filename.endswith(".swift"):
                continue
            path = os.path.join(folder, filename)
            try:
                with open(path, encoding="utf-8", newline="") as handle:
                    code = handle.read()
            except (OSError, UnicodeDecodeError):
                continue
            for row, _kind, symbol in find_symbols(code):
                if symbol == name:
                    results.append((path, row))
    return results


def diff_line_tag(line):
    """Which highlight tag (if any) a line of `git diff` output gets: added
    lines green, removed lines red, the +++/--- file-header lines neither."""
    if line.startswith("+++") or line.startswith("---"):
        return None
    if line.startswith("+"):
        return "diff_add"
    if line.startswith("-"):
        return "diff_remove"
    return None


def set_bundle_id(text, new_bundle):
    """Replace the bundleID line in an xtool.yml's text, or append one if
    there isn't one yet. Only ever touches that one line, so anything else
    already in the file - including fields this Studio doesn't know about -
    is left exactly as it was."""
    pattern = re.compile(r"^bundleID:.*$", re.M)
    line = f"bundleID: {new_bundle}"
    if pattern.search(text):
        return pattern.sub(line, text, count=1)
    if text and not text.endswith("\n"):
        text += "\n"
    return text + line + "\n"


class Editor(ttk.Frame):
    """One open file: text area with line numbers and highlighting."""

    def __init__(self, parent, path, content, on_change, palette):
        super().__init__(parent)
        self.path = path
        self.pending = None
        self.palette = palette
        self.gutter = tk.Canvas(self, width=46, bg=palette["gutter_bg"],
                                highlightthickness=0)
        self.text = tk.Text(self, wrap="none", undo=True, font="TkFixedFont",
                            bg=palette["text_bg"], fg=palette["text_fg"],
                            insertbackground=palette["insert"])
        scroll_y = ttk.Scrollbar(self, orient="vertical", command=self.text.yview)
        scroll_x = ttk.Scrollbar(self, orient="horizontal", command=self.text.xview)

        def scrolled(first, last):
            scroll_y.set(first, last)
            self.schedule()

        self.text.configure(yscrollcommand=scrolled, xscrollcommand=scroll_x.set)
        self.gutter.grid(row=0, column=0, sticky="ns")
        self.text.grid(row=0, column=1, sticky="nsew")
        scroll_y.grid(row=0, column=2, sticky="ns")
        scroll_x.grid(row=1, column=1, sticky="ew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(1, weight=1)

        for name, color in palette["colors"].items():
            self.text.tag_configure(name, foreground=color)
        self.text.tag_configure("jump", background=palette["jump"])
        self.text.tag_configure("found", background=palette["found"])
        self.text.tag_configure("error_mark", underline=True)
        self.text.tag_configure("warning_mark", underline=True)
        self.text.tag_configure("bracket_match", background=palette["bracket_match"])
        self.text.insert("1.0", content)
        self.text.edit_reset()
        self.text.edit_modified(False)

        def modified(_event):
            on_change(self)
            self.schedule()

        def newline(_event):
            line = self.text.get("insert linestart", "insert")
            indent = re.match(r"[ \t]*", line).group()
            if line.rstrip().endswith(("{", "(", "[")):
                indent += "    "
            self.text.insert("insert", "\n" + indent)
            self.text.see("insert")
            return "break"

        def tab(_event):
            self.text.insert("insert", "    ")
            return "break"

        self.text.bind("<<Modified>>", modified)
        self.text.bind("<KeyRelease>", lambda e: self.schedule())
        self.text.bind("<ButtonRelease-1>", lambda e: self.schedule())
        self.text.bind("<Configure>", lambda e: self.schedule())
        self.text.bind("<Return>", newline)
        self.text.bind("<Tab>", tab)
        self.schedule()

    def apply_theme(self, palette):
        self.palette = palette
        self.gutter.configure(bg=palette["gutter_bg"])
        self.text.configure(bg=palette["text_bg"], fg=palette["text_fg"],
                            insertbackground=palette["insert"])
        for name, color in palette["colors"].items():
            self.text.tag_configure(name, foreground=color)
        self.text.tag_configure("jump", background=palette["jump"])
        self.text.tag_configure("found", background=palette["found"])
        self.text.tag_configure("error_mark", underline=True)
        self.text.tag_configure("warning_mark", underline=True)
        self.text.tag_configure("bracket_match", background=palette["bracket_match"])

    def mark_issue(self, row, kind):
        """Underline the rest of the line at a build error/warning's row, in
        the same style Xcode marks a diagnostic inline in the editor. This is
        a plain underline (not colored red/yellow) - Tk's separate
        underline-color option isn't reliably available across Tk builds, so
        this stays with what every Tk install supports."""
        tag = "error_mark" if kind == "error" else "warning_mark"
        self.text.tag_add(tag, f"{row}.0", f"{row}.0 lineend")

    def clear_issue_marks(self):
        self.text.tag_remove("error_mark", "1.0", "end")
        self.text.tag_remove("warning_mark", "1.0", "end")

    @property
    def dirty(self):
        return bool(self.text.edit_modified())

    def content(self):
        return self.text.get("1.0", "end-1c")

    def word_under_cursor(self, event=None):
        """The identifier at a click position, or at the insertion cursor
        when there's no click event. Used for right-click Jump to
        Definition."""
        index = self.text.index(f"@{event.x},{event.y}") if event is not None else "insert"
        start = self.text.index(f"{index} wordstart")
        end = self.text.index(f"{index} wordend")
        return self.text.get(start, end)

    def schedule(self):
        if self.pending:
            self.after_cancel(self.pending)
        self.pending = self.after(120, self.redraw)

    def redraw(self):
        self.pending = None
        self.gutter.delete("all")
        index = self.text.index("@0,0")
        while True:
            info = self.text.dlineinfo(index)
            if info is None:
                break
            self.gutter.create_text(40, info[1], anchor="ne", fill=self.palette["gutter_fg"],
                                    font="TkFixedFont", text=index.split(".")[0])
            index = self.text.index(f"{index}+1line")
        tokens = tokens_for_path(self.path)
        if tokens is None:
            return
        code = self.content()
        if len(code) > 200_000:
            return
        for name in TAG_NAMES:
            self.text.tag_remove(name, "1.0", "end")
        for match in tokens.finditer(code):
            self.text.tag_add(match.lastgroup, f"1.0+{match.start()}c",
                              f"1.0+{match.end()}c")
        self.update_bracket_match(code)

    def update_bracket_match(self, code):
        """Highlight the bracket pair touching the cursor, the way Xcode
        flashes a matching brace. Looks at the character right after the
        cursor first, then the one right before it, so a cursor sitting
        between '()' and ')' still finds a match either side."""
        self.text.tag_remove("bracket_match", "1.0", "end")
        offset = len(self.text.get("1.0", "insert"))
        candidates = [offset]
        if offset > 0:
            candidates.append(offset - 1)
        for candidate in candidates:
            if candidate >= len(code):
                continue
            if code[candidate] not in BRACKET_PAIRS and code[candidate] not in BRACKET_PAIRS_REV:
                continue
            match = find_matching_bracket(code, candidate)
            if match is not None:
                for position in (candidate, match):
                    self.text.tag_add("bracket_match", f"1.0+{position}c",
                                      f"1.0+{position + 1}c")
            return


class Studio:
    def __init__(self, root):
        self.root = root
        self.config = load_config()
        self.dark = self.config.get("dark", True)
        self.project = None
        self.proc = None
        self.task = ""
        self.output = queue.Queue()
        self.editors = {}
        self.devices = {}
        self.issue_places = {}
        self.configuration = tk.StringVar(value="debug")
        self.device = tk.StringVar(value="Any device")
        self.status = tk.StringVar(value="Open or create a project")
        self.position = tk.StringVar(value="")
        root.geometry(self.config.get("geometry", "1100x720"))
        root.title("xtool Studio")
        self.build_menu()
        self.build_layout()
        self.apply_theme()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()

    # ---------- layout ----------
    def build_menu(self):
        menu = tk.Menu(self.root)

        def add(title, items):
            sub = tk.Menu(menu, tearoff=False)
            for item in items:
                if item is None:
                    sub.add_separator()
                    continue
                label, command, key = item
                sub.add_command(label=label, command=command,
                                accelerator=key.replace("Control", "Ctrl").replace(
                                    "slash", "/").replace("bracketright", "]")
                                if key else "")
                if key:
                    sequence = f"<{key.replace('+', '-')}>"

                    def handler(_event, command=command):
                        command()
                        return "break"

                    self.root.bind_all(sequence, handler)
                    # Stop Text's own Ctrl+O / Ctrl+F editing bindings.
                    self.root.bind_class("Text", sequence, handler)
            menu.add_cascade(label=title, menu=sub)
            return sub

        file_menu = add("File", [("New Project...", self.new_project, None),
                     ("Open Project...", self.open_dialog, "Control+o"),
                     ("Scan for Projects...", self.scan_projects, None),
                     ("Create xtool.yml", self.create_yaml, None),
                     ("Project Settings...", self.project_settings, None),
                     ("New Swift File...", self.new_file, "Control+n"),
                     ("Quick Open...", self.quick_open, "Control+p"),
                     None,
                     ("Rename...", self.rename_selected, None),
                     ("Delete", self.delete_selected, None),
                     ("Reveal in File Manager", self.reveal_selected, None),
                     None,
                     ("Save", self.save, "Control+s"),
                     ("Save All", self.save_all, None),
                     ("Close Tab", self.close_tab, "Control+w"),
                     ("Quit", self.close, "Control+q")])
        self.recent_menu = tk.Menu(file_menu, tearoff=False,
                                   postcommand=self.populate_recent_menu)
        file_menu.insert_cascade(2, label="Recent Projects", menu=self.recent_menu)
        add("Edit", [("Find...", self.find, "Control+f"),
                     ("Find in Project...", self.find_in_project, "Control+g"),
                     ("Show Symbols...", self.show_symbols, "Control+j"),
                     ("Toggle Comment", self.toggle_comment, "Control+slash"),
                     ("Jump to Definition", self.jump_to_definition_at_cursor,
                      "Control+bracketright")])
        product_items = [("Build", self.build, "Control+b"),
                         ("Run on Device", self.run_app, "Control+r")]
        if IS_MACOS:
            product_items.append(("Run on Simulator", self.run_simulator, None))
        product_items += [("Build IPA", self.ipa, None),
                          ("Stop", self.stop, "Control+period"),
                          None,
                          ("Clean Build Folder", self.clean, None),
                          ("Set Aside Objective-C", self.set_aside_objc, None),
                          ("Fix Errors", self.fix_errors, "Control+e"),
                          ("Convert to Swift (offline)", self.convert_objc_offline, None),
                          None,
                          ("Lint (SwiftLint)", self.lint, None),
                          ("Format (swift-format)", self.format_code, None)]
        add("Product", product_items)
        add("View", [("Toggle Dark Mode", self.toggle_theme, "Control+d")])
        add("Account", [("Sign in to Apple ID", self.sign_in, None)])
        add("Source Control", [("Refresh Status", self.refresh_git_status, None),
                               ("Commit...", self.commit, None)])
        add("Device", [("Refresh Devices", self.refresh_devices, None),
                       ("Install IPA...", self.install_ipa, None),
                       ("Launch App...", lambda: self.app_command("launch"), None),
                       ("Uninstall App...", lambda: self.app_command("uninstall"), None)])
        self.root.configure(menu=menu)

    def populate_recent_menu(self):
        self.recent_menu.delete(0, "end")
        recent = self.config.get("recent", [])
        if not recent:
            self.recent_menu.add_command(label="(No recent projects)", state="disabled")
            return
        for path in recent:
            self.recent_menu.add_command(label=path,
                                         command=lambda p=path: self.open_project(p))

    def build_layout(self):
        bar = ttk.Frame(self.root, padding=6)
        bar.pack(fill="x")
        ttk.Button(bar, text="\u25b6 Run", command=self.run_app).pack(side="left")
        ttk.Button(bar, text="Build", command=self.build).pack(side="left", padx=4)
        ttk.Button(bar, text="\u25a0 Stop", command=self.stop).pack(side="left")
        ttk.Combobox(bar, textvariable=self.configuration, width=8, state="readonly",
                     values=("debug", "release")).pack(side="left", padx=8)
        self.device_box = ttk.Combobox(bar, textvariable=self.device, width=38,
                                       state="readonly", values=("Any device",))
        self.device_box.pack(side="left")
        ttk.Button(bar, text="Refresh", command=self.refresh_devices).pack(side="left", padx=4)
        ttk.Label(bar, textvariable=self.status).pack(side="right")
        ttk.Label(bar, textvariable=self.position).pack(side="right", padx=(0, 12))
        self.progress_bar = ttk.Progressbar(bar, mode="determinate", length=150)
        self.progress_bar.pack(side="right", padx=(0, 12))

        main = ttk.PanedWindow(self.root, orient="horizontal")
        main.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(main, show="tree")
        self.tree.bind("<<TreeviewOpen>>", lambda e: self.expand(self.tree.focus()))
        self.tree.bind("<Double-1>", lambda e: self.open_selected())
        self.tree.bind("<Return>", lambda e: self.open_selected())
        self.tree.bind("<Button-3>", self.tree_context_menu)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.show_diff())
        main.add(self.tree, weight=1)

        right = ttk.PanedWindow(main, orient="vertical")
        main.add(right, weight=4)
        self.tabs = ttk.Notebook(right)
        right.add(self.tabs, weight=3)

        self.bottom = ttk.Notebook(right)
        right.add(self.bottom, weight=1)
        self.log = tk.Text(self.bottom, height=10, font="TkFixedFont", wrap="word",
                           state="disabled", bg=self.palette()["text_bg"],
                           fg=self.palette()["text_fg"])
        self.issues = ttk.Treeview(self.bottom, columns=("where", "message"),
                                   show="headings", height=8)
        self.issues.heading("where", text="Location")
        self.issues.heading("message", text="Issue")
        self.issues.column("where", width=220, stretch=False)
        self.issues.column("message", width=600)
        self.issues.bind("<<TreeviewSelect>>", lambda e: self.jump())
        self.diff_view = tk.Text(self.bottom, height=10, font="TkFixedFont", wrap="none",
                                 state="disabled", bg=self.palette()["text_bg"],
                                 fg=self.palette()["text_fg"])
        self.bottom.add(self.log, text="Console")
        self.bottom.add(self.issues, text="Issues")
        self.bottom.add(self.diff_view, text="Diff")

    # ---------- project and files ----------
    def open_dialog(self):
        folder = filedialog.askdirectory(initialdir=self.project or os.path.expanduser("~"))
        if folder:
            self.open_project(folder)

    def open_project(self, folder):
        if not os.path.isfile(os.path.join(folder, "Package.swift")):
            messagebox.showerror("Not a project", "That folder has no Package.swift.")
            return
        if not self.confirm_discard():
            return
        for editor in list(self.editors.values()):
            self.tabs.forget(editor)
            editor.destroy()
        self.editors.clear()
        self.project = os.path.abspath(folder)
        self.remember_project(self.project)
        self.root.title(f"{os.path.basename(self.project)} - xtool Studio")
        self.status.set("Ready")
        self.reload_tree()
        if not os.path.isfile(os.path.join(self.project, "xtool.yml")):
            if messagebox.askyesno("No xtool.yml",
                                   f"{self.project} has no xtool.yml. Create one?"):
                self.create_yaml()

    def remember_project(self, path):
        recent = [p for p in self.config.get("recent", []) if p != path]
        recent.insert(0, path)
        self.config["recent"] = recent[:8]
        self.config["project"] = path

    def toggle_comment(self):
        editor = self.current()
        if not editor:
            return
        text = editor.text
        ranges = text.tag_ranges("sel")
        if ranges:
            start = text.index(f"{ranges[0]} linestart")
            end = text.index(f"{ranges[1]} lineend")
        else:
            start = text.index("insert linestart")
            end = text.index("insert lineend")
        lines = text.get(start, end).split("\n")
        new_lines = toggle_comment_lines(lines)
        text.delete(start, end)
        text.insert(start, "\n".join(new_lines))

    def create_yaml(self):
        if not self.project:
            messagebox.showinfo("No project", "Open a project first.")
            return
        path = os.path.join(self.project, "xtool.yml")
        if os.path.exists(path):
            self.open_file(path)
            return
        name = re.sub(r"[^A-Za-z0-9-]", "", os.path.basename(self.project)) or "app"
        bundle = simpledialog.askstring("Create xtool.yml", "Bundle ID:",
                                        initialvalue=f"com.example.{name}")
        if not bundle:
            return
        if not re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", bundle):
            messagebox.showerror("Bad bundle ID", "Use a form like com.yourname.app")
            return
        try:
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(f"version: 1\nbundleID: {bundle}\n")
        except OSError as error:
            messagebox.showerror("Cannot create", str(error))
            return
        self.reload_tree()
        self.open_file(path)

    def project_settings(self):
        """A small form over xtool.yml's bundle ID, instead of hand-editing
        YAML. Only touches the bundleID line - anything else already in the
        file (including fields this Studio doesn't know about) is left
        exactly as it was."""
        if not self.project:
            messagebox.showinfo("No project", "Open a project first.")
            return
        path = os.path.join(self.project, "xtool.yml")
        try:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            text = ""
        match = re.search(r"^bundleID:\s*[\"']?([\w.-]+)", text, re.M)
        current_bundle = match.group(1) if match else ""

        top = tk.Toplevel(self.root)
        top.title("Project Settings")
        ttk.Label(top, text="Bundle ID:").grid(row=0, column=0, sticky="w", padx=8, pady=8)
        bundle_var = tk.StringVar(value=current_bundle)
        ttk.Entry(top, textvariable=bundle_var, width=40).grid(
            row=0, column=1, padx=8, pady=8)

        def save():
            new_bundle = bundle_var.get().strip()
            if not new_bundle:
                messagebox.showerror("Bad bundle ID", "Bundle ID can't be empty.")
                return
            if not re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", new_bundle):
                messagebox.showerror("Bad bundle ID", "Use a form like com.yourname.app")
                return
            updated = set_bundle_id(text, new_bundle)
            try:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(updated)
            except OSError as error:
                messagebox.showerror("Cannot save", str(error))
                return
            open_editor = self.editors.get(os.path.abspath(path))
            if open_editor:
                open_editor.text.delete("1.0", "end")
                open_editor.text.insert("1.0", updated)
                open_editor.text.edit_modified(False)
                self.retitle(open_editor)
            self.reload_tree()
            top.destroy()

        ttk.Button(top, text="Save", command=save).grid(
            row=1, column=0, columnspan=2, pady=8)

    def find_projects(self, top):
        found = []
        for folder, dirs, files in os.walk(top):
            depth = os.path.relpath(folder, top).count(os.sep)
            dirs[:] = [] if depth >= 3 else sorted(
                d for d in dirs if d not in SKIP_DIRS and not d.startswith("."))
            if "Package.swift" in files:
                found.append((folder, "xtool.yml" in files))
        return found

    def scan_projects(self):
        top = filedialog.askdirectory(title="Folder to scan",
                                      initialdir=os.path.expanduser("~"))
        if not top:
            return
        self.status.set("Scanning...")
        self.root.update_idletasks()
        found = self.find_projects(top)
        self.status.set(f"{len(found)} project(s) found")
        if not found:
            messagebox.showinfo("Scan", "No Package.swift found there.")
            return
        window = tk.Toplevel(self.root)
        window.title("Projects (double-click to open)")
        box = tk.Listbox(window, width=80, height=15)
        box.pack(fill="both", expand=True, padx=8, pady=8)
        for folder, has_yaml in found:
            box.insert("end", folder + ("" if has_yaml else "   (no xtool.yml)"))

        def choose(_event):
            if box.curselection():
                folder = found[box.curselection()[0]][0]
                window.destroy()
                self.open_project(folder)

        box.bind("<Double-1>", choose)
        box.bind("<Return>", choose)

    def reload_tree(self):
        self.tree.delete(*self.tree.get_children())
        if self.project:
            self.fill("", self.project)
        self.refresh_git_status()
        self.set_diff_text("")

    def fill(self, parent, folder):
        try:
            entries = sorted(os.scandir(folder),
                             key=lambda e: (not e.is_dir(), e.name.lower()))
        except OSError:
            return
        for entry in entries:
            if entry.name in SKIP_DIRS:
                continue
            self.tree.insert(parent, "end", iid=entry.path, text=entry.name)
            if entry.is_dir(follow_symlinks=False):
                self.tree.insert(entry.path, "end", iid=entry.path + "/\0", text="")

    def expand(self, path):
        children = self.tree.get_children(path)
        if len(children) == 1 and self.tree.item(children[0], "text") == "":
            self.tree.delete(children[0])
            self.fill(path, path)
            self.refresh_git_status()

    def refresh_git_status(self):
        """Color modified/untracked files in the tree, like Xcode's Source
        Control navigator. See show_diff() for the per-file diff panel."""
        if not self.project or not os.path.isdir(os.path.join(self.project, ".git")):
            return
        try:
            result = subprocess.run(
                ["git", "status", "--porcelain"], cwd=self.project,
                capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return
        if result.returncode != 0:
            return
        modified, untracked = set(), set()
        for line in result.stdout.splitlines():
            if len(line) < 4:
                continue
            code, rel = line[:2], line[3:]
            bucket = untracked if code == "??" else modified
            bucket.add(os.path.normpath(os.path.join(self.project, rel)))

        def walk(parent):
            for iid in self.tree.get_children(parent):
                if "\0" in iid:  # the lazy-load placeholder child, not a real path
                    continue
                norm = os.path.normpath(iid)
                if norm in untracked:
                    self.tree.item(iid, tags=("git_untracked",))
                elif norm in modified:
                    self.tree.item(iid, tags=("git_modified",))
                else:
                    self.tree.item(iid, tags=())
                walk(iid)

        walk("")

    def show_diff(self):
        """Fill the Diff tab with `git diff` for the selected tree file -
        a lightweight, read-only view, not a side-by-side editor."""
        if not self.project or not os.path.isdir(os.path.join(self.project, ".git")):
            self.set_diff_text("")
            return
        selection = self.tree.selection()
        if not selection or "\0" in selection[0] or os.path.isdir(selection[0]):
            self.set_diff_text("")
            return
        path = selection[0]
        try:
            result = subprocess.run(
                ["git", "diff", "--no-color", "--", path], cwd=self.project,
                capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self.set_diff_text("(couldn't run git diff)")
            return
        self.set_diff_text(result.stdout or "(no changes)")

    def set_diff_text(self, text):
        self.diff_view.configure(state="normal")
        self.diff_view.delete("1.0", "end")
        self.diff_view.insert("1.0", text)
        self.diff_view.tag_remove("diff_add", "1.0", "end")
        self.diff_view.tag_remove("diff_remove", "1.0", "end")
        for row, line in enumerate(text.splitlines(), 1):
            tag = diff_line_tag(line)
            if tag:
                self.diff_view.tag_add(tag, f"{row}.0", f"{row}.0 lineend")
        self.diff_view.configure(state="disabled")

    def commit(self):
        if not self.project or not os.path.isdir(os.path.join(self.project, ".git")):
            messagebox.showinfo("Commit", "This project isn't a git repository.")
            return
        if self.proc:
            self.write("Another task is running. Stop it first.\n")
            return
        if not self.save_all():
            return
        message = simpledialog.askstring("Commit", "Commit message:")
        if not message:
            return
        def after_commit():
            self.refresh_git_status()
            self.show_diff()

        self.start(["git", "add", "-A"], self.project, "git add",
                   done=lambda: self.start(
                       ["git", "commit", "-m", message], self.project, "Commit",
                       done=after_commit))

    def open_selected(self):
        path = self.tree.focus()
        if os.path.isfile(path):
            self.open_file(path)

    def tree_context_menu(self, event):
        item = self.tree.identify_row(event.y)
        if not item or "\0" in item:
            return
        self.tree.selection_set(item)
        self.tree.focus(item)
        menu = tk.Menu(self.root, tearoff=False)
        if os.path.isdir(item):
            menu.add_command(label="New File...", command=self.new_file)
            menu.add_separator()
        menu.add_command(label="Rename...", command=lambda: self.rename_path(item))
        menu.add_command(label="Delete", command=lambda: self.delete_path(item))
        menu.add_command(label="Reveal in File Manager",
                         command=lambda: self.reveal_path(item))
        menu.tk_popup(event.x_root, event.y_root)

    def editor_context_menu(self, event):
        editor = event.widget.master
        word = editor.word_under_cursor(event)
        menu = tk.Menu(self.root, tearoff=False)
        if word:
            menu.add_command(label=f"Jump to Definition of '{word}'",
                             command=lambda: self.jump_to_definition(word))
        else:
            menu.add_command(label="Jump to Definition", state="disabled")
        menu.tk_popup(event.x_root, event.y_root)

    def jump_to_definition_at_cursor(self):
        editor = self.current()
        if not editor:
            return
        word = editor.word_under_cursor()
        if word:
            self.jump_to_definition(word)

    def jump_to_definition(self, word):
        if not self.project:
            return
        results = find_definition(self.project, SKIP_DIRS, word)
        if not results:
            self.status.set(f"No definition found for '{word}'")
            return
        if len(results) == 1:
            path, row = results[0]
            self.goto(path, row)
            return
        top = tk.Toplevel(self.root)
        top.title(f"Definitions of '{word}'")
        listbox = tk.Listbox(top, width=90)
        listbox.pack(fill="both", expand=True)
        for path, row in results:
            listbox.insert("end", f"{os.path.relpath(path, self.project)}:{row}")

        def choose(_event=None):
            selection = listbox.curselection()
            if selection:
                path, row = results[selection[0]]
                self.goto(path, row)
                top.destroy()

        listbox.bind("<Double-Button-1>", choose)
        listbox.bind("<Return>", choose)

    def rename_selected(self):
        path = self.tree.focus()
        if path:
            self.rename_path(path)

    def delete_selected(self):
        path = self.tree.focus()
        if path:
            self.delete_path(path)

    def reveal_selected(self):
        path = self.tree.focus() or self.project
        if path:
            self.reveal_path(path)

    def rename_path(self, path):
        if not os.path.exists(path):
            return
        if self.project and os.path.abspath(path) == os.path.abspath(self.project):
            messagebox.showinfo("Rename", "Can't rename the project's root folder here.")
            return
        old_name = os.path.basename(path)
        new_name = simpledialog.askstring("Rename", "New name:", initialvalue=old_name)
        if not new_name or new_name == old_name:
            return
        new_path = os.path.join(os.path.dirname(path), new_name)
        if os.path.exists(new_path):
            messagebox.showerror("Rename", f"{new_name} already exists.")
            return
        open_editor = self.editors.get(os.path.abspath(path))
        if open_editor and open_editor.dirty:
            answer = messagebox.askyesnocancel(
                "Unsaved changes", f"Save {old_name} before renaming?")
            if answer is None:
                return
            if answer and not self.save(open_editor):
                return
        try:
            os.rename(path, new_path)
        except OSError as error:
            messagebox.showerror("Cannot rename", str(error))
            return
        if open_editor:
            del self.editors[os.path.abspath(path)]
            open_editor.path = new_path
            self.editors[os.path.abspath(new_path)] = open_editor
            self.retitle(open_editor)
        self.reload_tree()

    def delete_path(self, path):
        if not os.path.exists(path):
            return
        if self.project and os.path.abspath(path) == os.path.abspath(self.project):
            messagebox.showinfo("Delete", "Can't delete the project's root folder here.")
            return
        kind = "folder" if os.path.isdir(path) else "file"
        if not messagebox.askyesno("Delete", f"Delete this {kind}?\n\n{path}"):
            return
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
        except OSError as error:
            messagebox.showerror("Cannot delete", str(error))
            return
        abs_path = os.path.abspath(path)
        for key, editor in list(self.editors.items()):
            if key == abs_path or key.startswith(abs_path + os.sep):
                del self.editors[key]
                self.tabs.forget(editor)
                editor.destroy()
        self.reload_tree()

    def reveal_path(self, path):
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        opener = "open" if IS_MACOS else "xdg-open"
        try:
            subprocess.Popen([opener, folder], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError as error:
            messagebox.showerror("Cannot open", str(error))

    def open_file(self, path):
        path = os.path.abspath(path)
        if path not in self.editors:
            try:
                with open(path, encoding="utf-8", newline="") as handle:
                    content = handle.read()
            except (OSError, UnicodeDecodeError) as error:
                messagebox.showerror("Cannot open", str(error))
                return None
            editor = Editor(self.tabs, path, content, self.retitle, self.palette())
            editor.text.bind("<Button-3>", self.editor_context_menu)
            self.editors[path] = editor
            self.tabs.add(editor, text=os.path.basename(path))
        self.tabs.select(self.editors[path])
        self.editors[path].text.focus_set()
        return self.editors[path]

    def current(self):
        selected = self.tabs.select()
        return self.root.nametowidget(selected) if selected else None

    def retitle(self, editor):
        mark = " \u2022" if editor.dirty else ""
        self.tabs.tab(editor, text=os.path.basename(editor.path) + mark)

    def save(self, editor=None):
        editor = editor or self.current()
        if not editor:
            return True
        try:
            with open(editor.path, "w", encoding="utf-8", newline="") as handle:
                handle.write(editor.content())
        except OSError as error:
            messagebox.showerror("Cannot save", str(error))
            return False
        editor.text.edit_modified(False)
        self.retitle(editor)
        return True

    def save_all(self):
        return all([self.save(e) for e in self.editors.values() if e.dirty])

    def close_tab(self):
        editor = self.current()
        if not editor:
            return
        if editor.dirty:
            answer = messagebox.askyesnocancel(
                "Unsaved changes", f"Save {os.path.basename(editor.path)}?")
            if answer is None or (answer and not self.save(editor)):
                return
        self.tabs.forget(editor)
        del self.editors[editor.path]
        editor.destroy()

    def confirm_discard(self):
        if not any(e.dirty for e in self.editors.values()):
            return True
        answer = messagebox.askyesnocancel("Unsaved changes", "Save all files first?")
        if answer is None:
            return False
        return self.save_all() if answer else True

    def new_file(self):
        if not self.project:
            return
        selected = self.tree.focus()
        folder = os.path.join(self.project, "Sources")
        if selected and os.path.exists(selected):
            folder = selected if os.path.isdir(selected) else os.path.dirname(selected)
        path = filedialog.asksaveasfilename(initialdir=folder, defaultextension=".swift")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("import SwiftUI\n")
        except OSError as error:
            messagebox.showerror("Cannot create", str(error))
            return
        self.reload_tree()
        self.open_file(path)

    def new_project(self):
        if self.proc:
            messagebox.showinfo("Busy", "Stop the current task first.")
            return
        parent = filedialog.askdirectory(title="Where to create the project",
                                         initialdir=os.path.expanduser("~"))
        if not parent:
            return
        name = simpledialog.askstring("New Project", "Project name (letters and digits):")
        if not name:
            return
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", name):
            messagebox.showerror("Bad name", "Use letters and digits, starting with a letter.")
            return
        target = os.path.join(parent, name)
        self.start(["xtool", "new", name, "--skip-setup"], parent, "New project",
                   done=lambda: self.open_project(target))

    def find(self):
        editor = self.current()
        if not editor:
            return
        term = simpledialog.askstring("Find", "Find:")
        if not term:
            return
        text = editor.text
        text.tag_remove("found", "1.0", "end")
        start = text.search(term, "insert+1c", nocase=True) or \
            text.search(term, "1.0", nocase=True)
        if start:
            text.tag_add("found", start, f"{start}+{len(term)}c")
            text.mark_set("insert", start)
            text.see(start)

    def find_in_project(self):
        if not self.project:
            messagebox.showinfo("Find in Project", "Open a project first.")
            return
        term = simpledialog.askstring("Find in Project", "Find in all .swift files:")
        if not term:
            return
        needle = term.lower()
        results = []
        for folder, dirs, files in os.walk(self.project):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            for name in files:
                if not name.endswith(".swift"):
                    continue
                path = os.path.join(folder, name)
                try:
                    with open(path, encoding="utf-8", errors="ignore") as handle:
                        for number, text in enumerate(handle, 1):
                            if needle in text.lower():
                                results.append((path, number, text.strip()))
                except OSError:
                    continue
        if not results:
            messagebox.showinfo("Find in Project", f"No matches for '{term}'.")
            return
        window = tk.Toplevel(self.root)
        window.title(f"Find in Project: {term} ({len(results)} match{'es' if len(results) != 1 else ''})")
        box = tk.Listbox(window, width=120, height=20)
        box.pack(fill="both", expand=True, padx=8, pady=8)
        for path, number, text in results:
            box.insert("end", f"{os.path.relpath(path, self.project)}:{number}: {text}")

        def choose(_event):
            if box.curselection():
                path, number, _text = results[box.curselection()[0]]
                window.destroy()
                self.goto(path, number)

        box.bind("<Double-1>", choose)
        box.bind("<Return>", choose)

    def quick_open(self):
        if not self.project:
            messagebox.showinfo("Quick Open", "Open a project first.")
            return
        files = []
        for folder, dirs, names in os.walk(self.project):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
            for name in names:
                files.append(os.path.join(folder, name))
        files.sort(key=lambda p: os.path.relpath(p, self.project).lower())
        if not files:
            messagebox.showinfo("Quick Open", "No files found in this project.")
            return

        window = tk.Toplevel(self.root)
        window.title("Quick Open")
        entry = ttk.Entry(window)
        entry.pack(fill="x", padx=8, pady=(8, 4))
        box = tk.Listbox(window, width=70, height=18)
        box.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        state = {"shown": list(files)}

        def refresh(_event=None):
            needle = entry.get().lower()
            state["shown"] = ([f for f in files
                              if needle in os.path.relpath(f, self.project).lower()]
                              if needle else list(files))
            box.delete(0, "end")
            for f in state["shown"][:200]:
                box.insert("end", os.path.relpath(f, self.project))
            if state["shown"]:
                box.selection_set(0)

        def choose(_event=None):
            selection = box.curselection()
            index = selection[0] if selection else 0 if state["shown"] else None
            if index is not None:
                path = state["shown"][index]
                window.destroy()
                self.open_file(path)

        entry.bind("<KeyRelease>", refresh)
        entry.bind("<Return>", choose)
        box.bind("<Double-1>", choose)
        box.bind("<Return>", choose)
        refresh()
        entry.focus_set()

    def show_symbols(self):
        editor = self.current()
        if not editor:
            messagebox.showinfo("Symbols", "Open a Swift file first.")
            return
        symbols = find_symbols(editor.content())
        if not symbols:
            messagebox.showinfo(
                "Symbols", "No functions, structs, classes, enums, protocols "
                "or extensions found in this file.")
            return
        window = tk.Toplevel(self.root)
        window.title(f"Symbols in {os.path.basename(editor.path)}")
        box = tk.Listbox(window, width=50, height=18)
        box.pack(fill="both", expand=True, padx=8, pady=8)
        for number, kind, name in symbols:
            box.insert("end", f"{kind:10} {name}   (line {number})")

        def choose(_event):
            if box.curselection():
                number = symbols[box.curselection()[0]][0]
                window.destroy()
                self.goto(editor.path, number)

        box.bind("<Double-1>", choose)
        box.bind("<Return>", choose)

    def lint(self):
        self.project_task(["swiftlint"], "Lint")

    def format_code(self):
        # swift-format's exact subcommand/flags have shifted across versions
        # (standalone tool vs "swift format" built into newer toolchains). If
        # this errors, run `swift-format --help` and tell me the real flags.
        self.write("Using `swift-format format --in-place --recursive Sources` - "
                   "if this errors, run `swift-format --help` and let me know "
                   "the actual flags for your installed version.\n")
        self.project_task(["swift-format", "format", "--in-place", "--recursive",
                           "Sources"], "Format")

    # ---------- running commands ----------
    def write(self, value, tag=None):
        self.log.configure(state="normal")
        start = self.log.index("end-1c")
        self.log.insert("end", value)
        if tag:
            self.log.tag_add(tag, start, "end-1c")
        self.log.see("end")
        self.log.configure(state="disabled")

    def start(self, command, folder, task, done=None):
        if self.proc:
            self.write("Another task is running. Stop it first.\n")
            return
        executable = shutil.which(command[0])
        if not executable:
            self.write(f"{command[0]} not found in PATH.\n")
            return
        self.bottom.select(self.log)
        self.write(f"\n$ {' '.join(command)}\n")
        try:
            self.proc = subprocess.Popen(
                [executable, *command[1:]], cwd=folder, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                errors="replace", start_new_session=True)
        except OSError as error:
            self.write(f"{error}\n")
            return
        self.task = task
        self.done = done
        self.status.set(f"{task}...")
        threading.Thread(target=self.read, args=(self.proc,), daemon=True).start()

    def read(self, proc):
        for line in proc.stdout:
            self.output.put(line)
        self.output.put(proc.wait())

    def poll(self):
        for _ in range(500):
            if self.output.empty():
                break
            item = self.output.get()
            if isinstance(item, str):
                line = ANSI.sub("", item)
                level = CONSOLE_LEVEL.search(line)
                self.write(line, f"console_{level.group(1)}" if level else None)
                self.parse(line.rstrip("\n"))
                progress = parse_progress(line)
                if progress is not None:
                    done, total = progress
                    self.progress_bar.configure(maximum=total)
                    self.progress_bar["value"] = done
            else:
                self.finished(item)
        self.update_position()
        self.root.after(50, self.poll)

    def update_position(self):
        editor = self.current()
        if not editor:
            self.position.set("")
            return
        row, col = editor.text.index("insert").split(".")
        self.position.set(f"Line {row}, Col {int(col) + 1}")

    def parse(self, line):
        if self.task == "Finding devices":
            match = DEVICE.match(line)
            if match:
                name, kind, udid = match.groups()
                self.devices[f"{name} [{kind}] {udid[-6:]}"] = udid
        match = DIAGNOSTIC.match(line)
        other = XTOOL_DIAGNOSTIC.match(line)
        if match or other:
            if match:
                path, row, column, kind, message = match.groups()
            else:
                kind, path, row, column, message = other.groups()
            message = message.split(": FixIt(")[0]
            place = (path, int(row), int(column))
            if (place, message) in self.issue_places.values():
                return
            item = self.issues.insert("", "end", values=(
                f"{os.path.basename(path)}:{row}", f"{kind}: {message}"))
            self.issue_places[item] = (place, message)
            editor = self.editors.get(os.path.abspath(path))
            if editor:
                editor.mark_issue(int(row), kind)

    def finished(self, code):
        task, done = self.task, self.done
        self.proc = None
        self.task = ""
        ok = code == 0
        self.status.set(f"{task} {'succeeded' if ok else 'failed'}")
        self.write(f"{task} {'succeeded' if ok else f'failed (exit {code})'}.\n")
        if self.issue_places and not ok:
            self.bottom.select(self.issues)
        if task == "Finding devices":
            self.device_box.configure(values=("Any device", *self.devices))
            if self.device.get() not in self.devices:
                self.device.set(next(iter(self.devices), "Any device"))
        if ok and done:
            done()

    def palette(self):
        return PALETTES["dark"] if self.dark else PALETTES["light"]

    def toggle_theme(self):
        self.dark = not self.dark
        self.config["dark"] = self.dark
        self.apply_theme()

    def apply_theme(self):
        palette = self.palette()
        ui = palette["ui"]
        style = ttk.Style()
        self.root.configure(bg=ui["bg"])
        style.configure("TFrame", background=ui["bg"])
        style.configure("TLabel", background=ui["bg"], foreground=ui["fg"])
        style.configure("TButton", background=ui["button"], foreground=ui["fg"])
        style.map("TButton", background=[("active", ui["button_active"])])
        style.configure("TCombobox", fieldbackground=ui["field"],
                        background=ui["button"], foreground=ui["fg"])
        style.configure("TNotebook", background=ui["bg"])
        style.configure("TNotebook.Tab", background=ui["tab"], foreground=ui["fg"])
        style.map("TNotebook.Tab", background=[("selected", ui["tab_selected"])])
        style.configure("Treeview", background=ui["field"], fieldbackground=ui["field"],
                        foreground=ui["fg"])
        style.configure("Treeview.Heading", background=ui["tab"], foreground=ui["fg"])
        style.configure("TPanedwindow", background=ui["bg"])
        style.configure("TScrollbar", background=ui["button"], troughcolor=ui["bg"])
        self.log.configure(bg=palette["text_bg"], fg=palette["text_fg"],
                           insertbackground=palette["insert"])
        self.log.tag_configure("console_error", foreground=palette["console_error"])
        self.log.tag_configure("console_warning", foreground=palette["console_warning"])
        self.tree.tag_configure("git_modified", foreground=palette["git_modified"])
        self.tree.tag_configure("git_untracked", foreground=palette["git_untracked"])
        self.diff_view.configure(bg=palette["text_bg"], fg=palette["text_fg"])
        self.diff_view.tag_configure("diff_add", foreground=palette["git_untracked"])
        self.diff_view.tag_configure("diff_remove", foreground=palette["console_error"])
        for editor in self.editors.values():
            editor.apply_theme(palette)

    def jump(self):
        selected = self.issues.selection()
        if not selected:
            return
        (path, row, column), _ = self.issue_places[selected[0]]
        self.goto(path, row, column)

    def goto(self, path, row, column=1):
        """Open a file (if needed) and jump to a line/column in it. Shared by
        the Issues list, Find in Project, and the symbol outline, instead of
        each re-implementing the same tag/mark/see dance."""
        editor = self.open_file(path) if os.path.isfile(path) else None
        if editor:
            editor.text.tag_remove("jump", "1.0", "end")
            editor.text.tag_add("jump", f"{row}.0", f"{row}.0 lineend+1c")
            editor.text.mark_set("insert", f"{row}.{max(column - 1, 0)}")
            editor.text.see("insert")
        return editor

    def udid_args(self):
        udid = self.devices.get(self.device.get())
        return ["--udid", udid] if udid else []

    def project_task(self, args, task):
        if not self.project:
            self.write("Open a project first.\n")
            return
        if self.proc or not self.save_all():
            return
        self.issues.delete(*self.issues.get_children())
        self.issue_places.clear()
        for editor in self.editors.values():
            editor.clear_issue_marks()
        self.progress_bar["value"] = 0
        self.start(args, self.project, task)

    def set_aside_objc(self):
        title = "Set Aside Objective-C"
        editor = self.current()
        if not self.project or not editor or not editor.path.endswith(".swift"):
            messagebox.showinfo(title, "Open the broken .swift file first.")
            return
        code = editor.content()
        if not re.search(r"^[ \t]*(#import|#include|@interface|@implementation)\b",
                         code, re.M):
            messagebox.showinfo(title, "No Objective-C found in this file.")
            return
        stem = os.path.splitext(os.path.basename(editor.path))[0]
        if stem.endswith("App"):
            messagebox.showerror(title, "This is the app entry file. Fix it by hand.")
            return
        if stem == "ContentView":
            stub = ('import SwiftUI\n\n'
                    'struct ContentView: View {\n'
                    '    var body: some View {\n'
                    '        Text("Port in progress")\n'
                    '    }\n'
                    '}\n')
        else:
            stub = "import Foundation\n"
        saved = os.path.join(self.project, "ObjC", stem + ".m")
        if not messagebox.askyesno(title, f"Move this code to {saved}?"):
            return
        try:
            os.makedirs(os.path.dirname(saved), exist_ok=True)
            with open(saved, "x", encoding="utf-8") as handle:
                handle.write(code)
        except OSError as error:
            messagebox.showerror(title, str(error))
            return
        editor.text.delete("1.0", "end")
        editor.text.insert("1.0", stub)
        if self.save(editor):
            self.issues.delete(*self.issues.get_children())
            self.issue_places.clear()
            self.reload_tree()
            self.open_file(saved)

    def fix_errors(self):
        if self.proc:
            return
        errors = {}
        for item, ((path, row, column), message) in self.issue_places.items():
            if self.issues.item(item, "values")[1].startswith("error"):
                errors.setdefault(path, []).append((row, column, message))
        if not errors:
            messagebox.showinfo("Fix Errors", "No errors listed. Build first.")
            return
        changed, report = [], []
        for path, found in errors.items():
            editor = self.open_file(path) if os.path.isfile(path) else None
            if not editor:
                continue
            if OBJC.search(editor.content()):
                self.set_aside_objc()
                if not OBJC.search(editor.content()):
                    changed.append(f"moved Objective-C out of {os.path.basename(path)}")
                    continue
            needed = set()
            for _, _, message in found:
                missing = MISSING.search(message)
                for module, names in IMPORTS.items():
                    if missing and missing.group(1) in names.split():
                        if not re.search(rf"^import {module}\b", editor.content(), re.M):
                            needed.add(module)
            if needed:
                editor.text.insert("1.0", "".join(f"import {m}\n" for m in sorted(needed)))
                if self.save(editor):
                    changed.append(f"added import {', '.join(sorted(needed))}")
                continue
            lines = "\n".join(f"{r}:{c}: {m}" for r, c, m in found)
            code = "\n".join(f"{n:4} {t}" for n, t in
                             enumerate(editor.content().splitlines(), 1))
            report.append(f"File: {path}\nErrors:\n{lines}\n\nCode:\n{code}\n")
        for entry in changed:
            self.write(f"Fix Errors: {entry}\n")
        if report:
            self.root.clipboard_clear()
            self.root.clipboard_append("Fix these Swift errors.\n\n" + "\n".join(report))
            messagebox.showinfo("Fix Errors", "I can't fix some of these. The errors and "
                                "code are on your clipboard: paste them to Claude.")
        if changed:
            self.build()

    def find_swift_file(self, stem):
        sources = os.path.join(self.project, "Sources")
        for folder, _dirs, files in os.walk(sources):
            if stem + ".swift" in files:
                return os.path.join(folder, stem + ".swift")
        for folder, _dirs, files in os.walk(sources):
            if any(f.endswith("App.swift") for f in files):
                return os.path.join(folder, stem + ".swift")
        return os.path.join(sources, stem + ".swift")

    def convert_objc_offline(self):
        title = "Convert to Swift (offline)"
        editor = self.current()
        if not self.project or not editor or not editor.path.endswith((".m", ".mm", ".h")):
            messagebox.showinfo(title, "Open the .m, .mm or .h file you want converted first.")
            return
        stem = os.path.splitext(os.path.basename(editor.path))[0]
        swift, todo_count = objc_to_swift(editor.content())
        target = self.find_swift_file(stem)

        # A .h and .m (or .mm) for the same class both map to the same
        # Thing.swift target. Converting one after the other must not
        # silently overwrite what the first one wrote.
        mode = "w"
        if os.path.isfile(target):
            try:
                with open(target, encoding="utf-8") as handle:
                    existing = handle.read()
            except OSError:
                existing = ""
            if existing.strip() and "Port in progress" not in existing:
                choice = messagebox.askyesnocancel(
                    title, f"{os.path.basename(target)} already has content - maybe "
                    f"from converting its .h or .m pair already. Append this "
                    f"translation to it instead of overwriting?\n\n"
                    f"Yes = append, No = overwrite, Cancel = stop.")
                if choice is None:
                    return
                mode = "a" if choice else "w"

        verb = "Append to" if mode == "a" else "Write"
        if not messagebox.askyesno(title, f"{verb} a best-effort Swift translation "
                                   f"{'onto' if mode == 'a' else 'to'} "
                                   f"{os.path.basename(target)}? Nothing is sent "
                                   f"anywhere - this runs locally."):
            return
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, mode, encoding="utf-8") as handle:
                if mode == "a":
                    handle.write("\n")
                handle.write(swift)
        except OSError as error:
            messagebox.showerror(title, str(error))
            return
        self.write(f"{'Appended to' if mode == 'a' else 'Wrote'} {target}\n")
        self.reload_tree()
        self.open_file(target)
        if todo_count:
            messagebox.showwarning(
                title, f"{todo_count} line(s) could not be auto-converted and are "
                f"marked '// TODO:' with the original line commented out below them. "
                f"Fix those by hand, then build.")
        elif messagebox.askyesno(title, "Build now?"):
            self.build()

    def build(self):
        self.project_task(["xtool", "dev", "build", "-c", self.configuration.get()], "Build")

    def run_app(self):
        self.project_task(["xtool", "dev", "run", "-c", self.configuration.get(),
                           *self.udid_args()], "Run")

    def run_simulator(self):
        # The "-s" flag is what xtool-org/xtool's own issue #68 / PR #74
        # describe for booted-simulator runs, as of researching this without
        # access to a Mac to confirm directly. If your installed xtool
        # rejects it, run `xtool dev run --help` and tell me the real flag.
        self.write("Using xtool's simulator flag (-s) per xtool-org/xtool "
                   "issue #68 - if this errors, run `xtool dev run --help` "
                   "and let me know the actual flag name.\n")
        self.project_task(["xtool", "dev", "run", "-c", self.configuration.get(), "-s"],
                          "Run (Simulator)")

    def ipa(self):
        self.project_task(["xtool", "dev", "build", "--ipa", "-c",
                           self.configuration.get()], "Build IPA")

    def clean(self):
        self.project_task(["swift", "package", "clean"], "Clean")

    def refresh_devices(self):
        if self.proc:
            return
        self.devices.clear()
        self.start(["xtool", "devices", "--no-wait"], None, "Finding devices")

    def sign_in(self):
        if self.proc:
            self.write("Another task is running. Stop it first.\n")
            return
        self.write("xtool will print a URL and/or open your browser - sign in "
                   "there with your Apple ID, then come back here.\n")
        self.start(["xtool", "auth", "login"], self.project, "Sign in to Apple ID")

    def install_ipa(self):
        path = filedialog.askopenfilename(initialdir=self.project,
                                          filetypes=[("iOS app", "*.ipa"), ("All files", "*")])
        if path:
            self.start(["xtool", "install", *self.udid_args(), path], None, "Install")

    def bundle_id(self):
        try:
            with open(os.path.join(self.project or "", "xtool.yml"), encoding="utf-8") as handle:
                match = re.search(r"^bundleID:\s*[\"']?([\w.-]+)", handle.read(), re.M)
            return match.group(1) if match else ""
        except OSError:
            return ""

    def app_command(self, verb):
        value = simpledialog.askstring(
            f"{verb.title()} app",
            "Bundle ID (free accounts may need the XTL-TEAMID. prefix):",
            initialvalue=self.bundle_id())
        if value:
            self.start(["xtool", verb, *self.udid_args(), value], None, verb.title())

    def stop(self):
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def close(self):
        if self.confirm_discard():
            self.config["geometry"] = self.root.geometry()
            self.config["dark"] = self.dark
            save_config(self.config)
            self.stop()
            self.root.destroy()


def main():
    root = tk.Tk()
    style = ttk.Style()
    style.theme_use("clam")
    line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
    style.configure("Treeview", rowheight=line + 6)
    studio = Studio(root)
    if os.path.isfile("Package.swift") and os.path.isfile("xtool.yml"):
        studio.open_project(os.getcwd())
    else:
        last = studio.config.get("project")
        if last and os.path.isfile(os.path.join(last, "Package.swift")):
            studio.open_project(last)
    root.mainloop()


if __name__ == "__main__":
    main()