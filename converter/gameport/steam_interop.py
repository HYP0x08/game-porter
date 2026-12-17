"""The table an IL2CPP game's runtime (pehost) needs to call the Mac libsteam_api.dylib for a Windows game.

A Windows IL2CPP game calls Steam's flat C API from translated x86-64 code, so every call crosses two differences:
  - calling conventions: Windows x64 passes argument i in register/slot i (floats in xmm i), structs of other sizes
    than 1, 2, 4 or 8 bytes by reference, and returns such structs through a hidden first argument; Apple's arm64
    passes floats in the next free v register, small structs in registers, packs stack arguments by size, and wants
    8- and 16-bit arguments extended by the caller;
  - struct layout: Valve's Windows SDK packs callback and many other structs to 8 bytes, the Mac SDK to 4, so a
    struct that holds a 64-bit field after a 4-byte one has other offsets on each side.

Neither can be read from the call itself, and IL2CPP keeps no DllImport entry points and no marshaling sizes in the
API pehost can query. They come from the C# of the Steamworks.NET package the Mac library comes from (the same
Steamworks SDK version as that library): NativeMethods.cs gives each flat-API function's C signature, and the
structs (SteamCallbacks.cs, SteamStructs.cs, types/) give both layouts, because Steamworks.NET declares exactly the
structs whose packing differs with Pack = Packsize.value (8 on Windows, 4 on macOS and Linux).

The table is plain text (Contents/Resources/Data/gameport_steam.txt), read by pehost/src/steam.c:
    gameport-steam-interop 1
    source <package file name>
    struct <id> <name> <size on Windows> <size on Mac> <alignment on Mac> <hfa: - | f<n> | d<n>> <copies>
        copies: <Windows offset>:<Mac offset>:<bytes> ..., the bytes that carry data, in Windows-offset order
    callback <k_iCallback> <struct id>
    fn <entry point> <return> <parameter> ...
        u8 s8 u16 s16 u32 s32 u64 s64 p (integers, pointers)  f32 f64  v (no return)
        cb (a function pointer the game passes: the game's code can't be called from Mac code)
        S<id> (struct by value)  R<id>i / R<id>o / R<id>b (pointer to a struct the call reads / writes / both)
    nofn <entry point> <reason>

The table describes Valve's flat C API (what the Windows steam_api64.dll does), whichever binding the game uses:
Steamworks.NET's declarations reproduce Valve's (its own Packsize.Test checks the struct sizes against the library),
so a game built with another binding, such as Facepunch.Steamworks, gets exactly what the Windows library would give
it. Functions the game names that the package doesn't declare are refused by name (pehost logs why), except Valve's
versioned interface accessors (SteamAPI_SteamUser_v023 and the like), which all take nothing and return a pointer.
Pure Python, stdlib only.
"""
import ast
import re
import tarfile
import zlib
from pathlib import Path

TABLE_NAME = "gameport_steam.txt"  # in the app: Contents/Resources/Data/gameport_steam.txt
FORMAT = "gameport-steam-interop 1"

# Steam's flat API functions whose arguments include an object of the game's own (C++ vtables made of the game's
# functions) that the Mac library would call: Windows code can't run there, so these are refused.
GUEST_OBJECT_PARAMS = {"pRequestServersResponse", "pSignaling", "pContext"}
GUEST_OBJECT_FUNCTIONS = {"SteamInternal_ContextInit": "passes a callback the Mac library would call"}
# Valve's interface accessors: `ISteamUser *SteamAPI_SteamUser_v023()`, `SteamAPI_SteamNetworkingUtils_SteamAPI_v004()`
ACCESSOR = re.compile(r"^SteamAPI_Steam[A-Za-z]+(?:_SteamAPI)?_v\d+$")

_PRIMITIVES = {
    "byte": "u8", "System.Byte": "u8", "sbyte": "s8", "short": "s16", "ushort": "u16", "int": "s32", "uint": "u32",
    "long": "s64", "ulong": "u64", "float": "f32", "double": "f64", "IntPtr": "p", "System.IntPtr": "p",
    "UIntPtr": "p", "System.UIntPtr": "p",
}
_SIZES = {"u8": 1, "s8": 1, "u16": 2, "s16": 2, "u32": 4, "s32": 4, "u64": 8, "s64": 8, "f32": 4, "f64": 8, "p": 8}
_ENUM_BASE = {"byte": "u8", "sbyte": "s8", "short": "s16", "ushort": "u16", "int": "s32", "uint": "u32",
              "long": "s64", "ulong": "u64"}
GAME_PACK, MAC_PACK = 8, 4  # Packsize.value in a Windows build and on macOS


class InteropError(Exception):
    """The package's C# can't be read into a table (the message says what was missing)."""


# ---- C# reading ----------------------------------------------------------------------------------------------------
_TOKEN = re.compile(r'"(?:\\.|[^"\\\n])*"|@"(?:""|[^"])*"|//[^\n]*|/\*.*?\*/', re.S)


def _strip_comments(src):
    return _TOKEN.sub(lambda m: m.group(0) if m.group(0)[0] in '"@' else " ", src)


def read_package_sources(package_path):
    """{file name: C# text} for the Steamworks.NET runtime sources in a .unitypackage (a gzip'd tar of GUID folders,
    each with a `pathname` and an `asset`). Raises InteropError when there are none."""
    entries = {}
    try:
        with tarfile.open(package_path, "r:gz") as tar:
            for member in tar.getmembers():
                guid, _, part = member.name.lstrip("./").partition("/")
                if member.isfile() and part in ("pathname", "asset"):
                    f = tar.extractfile(member)
                    if f is not None:
                        entries.setdefault(guid, {})[part] = f.read()
    except (OSError, EOFError, tarfile.TarError, zlib.error) as exc:
        raise InteropError(f"can't read {Path(package_path).name} ({exc})") from exc
    sources = {}
    for parts in entries.values():
        path = parts.get("pathname", b"").decode("utf-8", "replace").splitlines()
        path = path[0].strip() if path else ""
        if path.endswith(".cs") and "/Editor/" not in path and "asset" in parts:
            sources.setdefault(Path(path).name, parts["asset"].decode("utf-8-sig", "replace"))
    if "NativeMethods.cs" not in sources:
        raise InteropError(f"{Path(package_path).name} has no Steamworks.NET NativeMethods.cs")
    return sources


def _evaluate(expr, names, seen=()):
    """An integer C# constant expression (numbers, + - * / << >> | & ~, casts, other constants)."""
    text = re.sub(r"\((?:int|uint|long|ulong|short|ushort|byte|sbyte)\)", "", expr)
    text = re.sub(r"\bConstants\.", "", text)
    text = re.sub(r"\b(0[xX][0-9a-fA-F]+|\d+)(?:[uU][lL]?|[lL][uU]?)\b", r"\1", text).replace("/", "//")
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError as exc:
        raise InteropError(f"can't read the constant expression {expr!r}") from exc
    ops = {ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b,
           ast.FloorDiv: lambda a, b: a // b, ast.LShift: lambda a, b: a << b, ast.RShift: lambda a, b: a >> b,
           ast.BitOr: lambda a, b: a | b, ast.BitAnd: lambda a, b: a & b}

    def walk(node):
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            return ops[type(node.op)](walk(node.left), walk(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.Invert, ast.UAdd)):
            v = walk(node.operand)
            return -v if isinstance(node.op, ast.USub) else ~v if isinstance(node.op, ast.Invert) else v
        if isinstance(node, ast.Name) and node.id in names and node.id not in seen:
            return _evaluate(names[node.id], names, seen + (node.id,))
        raise InteropError(f"can't read the constant expression {expr!r}")
    return walk(tree)


def _block_end(text, start):
    """Index just past the brace block that opens at text[start] == '{'."""
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return i + 1
    raise InteropError("unbalanced braces")


def _top_level_statements(body):
    """The statements directly in a type body (fields, constants): blocks (methods, properties, nested types) are
    left out with the declaration they belong to."""
    out, cur, i = [], [], 0
    while i < len(body):
        ch = body[i]
        if ch == "{":
            i = _block_end(body, i)
            cur = []  # a method, property, nested type or initializer: not a field
            continue
        if ch == ";":
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    return [s for s in out if s]


def _split_attributes(stmt):
    """('[A][B(x)]', 'rest') for a statement that starts with attributes."""
    attrs, i = [], 0
    stmt = stmt.strip()
    while stmt[i:i + 1] == "[":
        depth = 0
        for j in range(i, len(stmt)):
            if stmt[j] == "[":
                depth += 1
            elif stmt[j] == "]":
                depth -= 1
                if depth == 0:
                    attrs.append(stmt[i + 1:j])
                    i = j + 1
                    break
        else:
            break
        while stmt[i:i + 1].isspace():
            i += 1
    return attrs, stmt[i:].strip()


class Struct:
    def __init__(self, name, parent, attrs, body):
        self.name, self.parent, self.nested = name, parent, {}
        layout = next((a for a in attrs if re.search(r"\bStructLayout\b", a)), "")
        self.explicit = "LayoutKind.Explicit" in layout
        pack = re.search(r"\bPack\s*=\s*([\w.]+)", layout)
        if pack and pack.group(1) == "Packsize.value":
            self.packs = (GAME_PACK, MAC_PACK)
        elif pack and pack.group(1).isdigit():
            self.packs = (int(pack.group(1)),) * 2
        else:
            self.packs = (8, 8)  # sequential without Pack: natural alignment up to 8 bytes, the same everywhere
        size = re.search(r"\bSize\s*=\s*(\d+)", layout)
        self.min_size = int(size.group(1)) if size else 0
        self.body, self.fields, self.callback_expr = body, [], None

    @property
    def full_name(self):
        return f"{self.parent.full_name}.{self.name}" if self.parent else self.name


def parse_sources(sources):
    """Read constants, enums, delegates, structs and the steam_api P/Invokes from the package's C#."""
    text = {name: _strip_comments(src) for name, src in sources.items()}
    constants = {}
    for name, src in text.items():
        for m in re.finditer(r"\bconst\s+(?:int|uint|long|ulong|short|ushort|byte|sbyte)\s+(\w+)\s*=\s*([^;]+);",
                             src):
            if name == "SteamConstants.cs" or m.group(1) not in constants:
                constants.setdefault(m.group(1), m.group(2))
    enums = {}
    for src in text.values():
        for m in re.finditer(r"\benum\s+(\w+)\s*(?::\s*(\w+))?\s*\{", src):
            enums.setdefault(m.group(1), _ENUM_BASE.get(m.group(2) or "int", "s32"))
    delegates = set()
    for src in text.values():
        delegates.update(re.findall(r"\bdelegate\s+[\w.\[\]]+\s+(\w+)\s*\(", src))
    structs = {}
    for src in text.values():
        _collect_structs(src, structs)
    functions = _pinvokes(text.get("NativeMethods.cs", ""))
    return {"constants": constants, "enums": enums, "delegates": delegates, "structs": structs,
            "functions": functions}


_STRUCT = re.compile(r"((?:\[[^\[\]]*(?:\[[^\[\]]*\][^\[\]]*)*\]\s*)*)"
                     r"(?:(?:public|internal|private|protected|unsafe|readonly|partial)\s+)*struct\s+(\w+)[^{;=]*\{")


def _collect_structs(src, out):
    """Every struct in src. A struct inside another is recorded in its parent (the innermost one around it); the
    others by name (the first definition wins)."""
    found = []
    for m in _STRUCT.finditer(src):
        start = m.end() - 1
        found.append((start, _block_end(src, start), m))
    made = []
    for start, end, m in found:
        enclosing = [(s2, e2, st) for s2, e2, st in made if s2 < start < e2]
        parent = max(enclosing, key=lambda x: x[0])[2] if enclosing else None
        attrs, _ = _split_attributes(m.group(1))
        s = Struct(m.group(2), parent, attrs, src[start + 1:end - 1])
        made.append((start, end, s))
        if parent is not None:
            parent.nested.setdefault(s.name, s)
        else:
            out.setdefault(s.name, s)
        for stmt in _top_level_statements(s.body):
            fattrs, decl = _split_attributes(stmt)
            if re.search(r"\b(static|const)\b", decl):
                cb = re.match(r"(?:public\s+)?const\s+int\s+k_iCallback\s*=\s*(.+)$", decl)
                if cb:
                    s.callback_expr = cb.group(1)
                continue
            f = re.match(r"^(?:(?:public|private|internal|protected|readonly|new|volatile)\s+)*"
                         r"([\w.]+(?:\[\])?)\s+(\w+(?:\s*,\s*\w+)*)$", decl)
            if f:  # `float x, y;` declares two fields
                s.fields += [(f.group(1), name.strip(), fattrs) for name in f.group(2).split(",")]


_PINVOKE = re.compile(r"\[DllImport\(([^\]]*?)\)\]\s*((?:\[[^\]]*\]\s*)*)(?:public|internal|private)?\s*static\s+"
                      r"extern\s+([\w.\[\]]+)\s+(\w+)\s*\(((?:[^()]|\((?:[^()]|\([^()]*\))*\))*)\)\s*;", re.S)
_DLLIMPORT = re.compile(r"\[DllImport\(")


def _pinvokes(src):
    """[(entry point, return type, return attributes, [(attrs, modifier, type, name)])] for the steam_api imports."""
    out = []
    for m in _PINVOKE.finditer(src):
        dll, rattrs, ret, name, params = m.groups()
        lib = dll.split(",")[0].strip()
        if lib not in ("NativeLibraryName", '"steam_api64"', '"steam_api"'):
            continue  # e.g. sdkencryptedappticket, which the Mac bundle doesn't contain
        entry = re.search(r'EntryPoint\s*=\s*"(\w+)"', dll)
        plist = []
        for p in _split_params(params):
            attrs, decl = _split_attributes(p)
            pm = re.match(r"^(?:(ref|out|in|params)\s+)?([\w.]+(?:\[\])?)\s+(\w+)$", decl)
            if not pm:
                raise InteropError(f"can't read a parameter of {name}: {p!r}")
            plist.append((attrs, pm.group(1) or "", pm.group(2), pm.group(3)))
        out.append((entry.group(1) if entry else name, ret, rattrs, plist))
    imports = len(_DLLIMPORT.findall(src))
    if imports != len(_PINVOKE.findall(src)):  # a declaration the pattern can't read would vanish from the table
        raise InteropError(f"can't read {imports - len(_PINVOKE.findall(src))} of the DllImport declarations")
    return out


def _split_params(params):
    out, depth, cur = [], 0, []
    for ch in params:
        if ch in "[(<":
            depth += 1
        elif ch in "])>":
            depth -= 1
        if ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


# ---- layouts -------------------------------------------------------------------------------------------------------
class Layouts:
    """Windows (Pack 8) and Mac (Pack 4) layouts of the package's structs, and the copies between them."""

    def __init__(self, parsed):
        self.p = parsed
        self._layout = {}

    def find(self, type_name, scope=None):
        """The Struct named type_name as seen from inside `scope` (nested types first), or None."""
        parts = type_name.split(".")
        s = scope
        while s is not None:
            hit = s.nested.get(parts[0])
            if hit:
                for part in parts[1:]:
                    hit = hit.nested.get(part) if hit else None
                if hit:
                    return hit
            s = s.parent
        hit = self.p["structs"].get(parts[0])
        for part in parts[1:]:
            hit = hit.nested.get(part) if hit else None
        if hit is None and len(parts) > 1:
            hit = self.p["structs"].get(parts[-1])
        return hit

    def field_kind(self, type_name, attrs, scope):
        """('scalar', cls) | ('struct', Struct) | ('array', kind, n) | ('bytes', n) for a struct field."""
        marshal = next((a for a in attrs if re.match(r"\s*MarshalAs\b", a)), "")
        size_const = re.search(r"SizeConst\s*=\s*([^,)]+)", marshal)
        n = _evaluate(size_const.group(1), self.p["constants"]) if size_const else None
        if "ByValTStr" in marshal:
            return ("bytes", n)
        if type_name.endswith("[]"):
            if "ByValArray" not in marshal or n is None:
                return ("scalar", "p")  # a managed array reference: marshaled as a pointer
            return ("array", self.field_kind(type_name[:-2], [], scope), n)
        if type_name == "bool":
            return ("scalar", "u8" if "I1" in marshal or "U1" in marshal else "u32")
        if type_name == "char":
            return ("scalar", "u8")  # Ansi structs (the default) marshal char as one byte
        if type_name in _PRIMITIVES:
            return ("scalar", _PRIMITIVES[type_name])
        if type_name.split(".")[-1] in self.p["enums"]:
            return ("scalar", self.p["enums"][type_name.split(".")[-1]])
        s = self.find(type_name, scope)
        if s is not None:
            return ("struct", s)
        if type_name.split(".")[-1] in self.p["delegates"] or type_name in ("string", "object"):
            return ("scalar", "p")
        raise InteropError(f"unknown field type {type_name} in {scope.full_name if scope else '?'}")

    def kind_size_align(self, kind, mac):
        if kind[0] == "scalar":
            return _SIZES[kind[1]], _SIZES[kind[1]]
        if kind[0] == "bytes":
            return kind[1], 1
        if kind[0] == "array":
            size, align = self.kind_size_align(kind[1], mac)
            return size * kind[2], align
        lay = self.layout(kind[1], mac)
        return lay["size"], lay["align"]

    def layout(self, s, mac):
        """{"size", "align", "fields": [(offset, kind)]} of struct s on the Mac (Pack 4) or in the Windows game."""
        key = (id(s), mac)
        if key in self._layout:
            if self._layout[key] is None:
                raise InteropError(f"{s.full_name} contains itself")
            return self._layout[key]
        self._layout[key] = None
        pack = s.packs[1 if mac else 0]
        off = end = 0
        max_align = 1
        fields = []
        for type_name, name, attrs in s.fields:
            kind = self.field_kind(type_name, attrs, s)
            size, align = self.kind_size_align(kind, mac)
            align = min(align, pack)
            if s.explicit:
                fo = next((re.search(r"\d+", a) for a in attrs if re.match(r"\s*FieldOffset\b", a)), None)
                if fo is None:
                    raise InteropError(f"{s.full_name}.{name} has no FieldOffset")
                at = int(fo.group(0))
            else:
                at = (off + align - 1) // align * align
            fields.append((at, kind))
            off = at + size
            end = max(end, off)
            max_align = max(max_align, align)
        size = max((end + max_align - 1) // max_align * max_align, s.min_size, 1)
        self._layout[key] = {"size": size, "align": max_align, "fields": fields}
        return self._layout[key]

    def copies(self, s, base8=0, base4=0):
        """The (Windows offset, Mac offset, bytes) runs that carry a struct's data between its two layouts."""
        ops = []
        game, mac = self.layout(s, False), self.layout(s, True)
        for (o8, kind), (o4, _) in zip(game["fields"], mac["fields"]):
            ops += self._kind_copies(kind, base8 + o8, base4 + o4)
        return _merge(ops)

    def _kind_copies(self, kind, o8, o4):
        if kind[0] == "struct" and self.differs(kind[1]):
            return self.copies(kind[1], o8, o4)
        if kind[0] == "array" and kind[1][0] == "struct" and self.differs(kind[1][1]):
            s8, _ = self.kind_size_align(kind[1], False)
            s4, _ = self.kind_size_align(kind[1], True)
            return [op for i in range(kind[2]) for op in self.copies(kind[1][1], o8 + i * s8, o4 + i * s4)]
        size, _ = self.kind_size_align(kind, True)
        return [(o8, o4, size)]

    def differs(self, s):
        """True when the struct's Mac layout (offsets or size) is not its Windows one."""
        game, mac = self.layout(s, False), self.layout(s, True)
        if game["size"] != mac["size"]:
            return True
        return any(a[0] != b[0] or (a[1][0] == "struct" and self.differs(a[1][1]))
                   or (a[1][0] == "array" and a[1][1][0] == "struct" and self.differs(a[1][1][1]))
                   for a, b in zip(game["fields"], mac["fields"]))

    def hfa(self, s):
        """'f<n>' / 'd<n>' when the Mac layout is a homogeneous float aggregate (arm64 passes it in v registers)."""
        leaves = []

        def walk(kind, times=1):
            if kind[0] == "scalar":
                leaves.extend([kind[1]] * times)
            elif kind[0] == "array":
                walk(kind[1], times * kind[2])
            elif kind[0] == "bytes":
                leaves.extend(["u8"] * kind[1] * times)
            else:
                for _ in range(times):
                    for _o, k in self.layout(kind[1], True)["fields"]:
                        walk(k)
        for _o, k in self.layout(s, True)["fields"]:
            walk(k)
        if leaves and len(leaves) <= 4 and len(set(leaves)) == 1 and leaves[0] in ("f32", "f64"):
            if _SIZES[leaves[0]] * len(leaves) == self.layout(s, True)["size"]:
                return f"{leaves[0][0]}{len(leaves)}"
        return "-"

    def scalar_wrapper(self, s):
        """The integer class of a struct that is one integer field (Steam's handle types), else None."""
        lay = self.layout(s, True)
        if len(lay["fields"]) != 1 or self.differs(s):
            return None
        kind = lay["fields"][0][1]
        if kind[0] == "struct":
            return self.scalar_wrapper(kind[1])
        if kind[0] == "scalar" and kind[1] not in ("f32", "f64") and _SIZES[kind[1]] == lay["size"]:
            return kind[1]
        return None


def _merge(ops):
    out = []
    for o8, o4, n in sorted(set(ops)):
        if n <= 0:
            continue
        if out and out[-1][0] + out[-1][2] == o8 and out[-1][1] + out[-1][2] == o4:
            out[-1] = (out[-1][0], out[-1][1], out[-1][2] + n)
        elif out and out[-1][0] <= o8 < out[-1][0] + out[-1][2] and o8 - out[-1][0] == o4 - out[-1][1]:
            end = max(out[-1][0] + out[-1][2], o8 + n)  # an overlapping union member
            out[-1] = (out[-1][0], out[-1][1], end - out[-1][0])
        else:
            out.append((o8, o4, n))
    return out


# ---- the table -----------------------------------------------------------------------------------------------------
def build_table(sources, source_name="", required=()):
    """(table text, summary) from the package's C# sources ({file name: text}). `required`: the Steam functions the game
    names; those the package doesn't declare get an accessor line or a refusal (summary["undeclared"])."""
    parsed = parse_sources(sources)
    lay = Layouts(parsed)
    ids, struct_lines = {}, []

    def struct_id(s):
        if id(s) not in ids:
            ids[id(s)] = len(ids)
            game, mac = lay.layout(s, False), lay.layout(s, True)
            copies = " ".join(f"{a}:{b}:{n}" for a, b, n in lay.copies(s))
            struct_lines.append(f"struct {ids[id(s)]} {s.full_name} {game['size']} {mac['size']} {mac['align']} "
                                f"{lay.hfa(s)} {copies}".rstrip())
        return ids[id(s)]

    callbacks, differing = [], 0
    for s in sorted(parsed["structs"].values(), key=lambda s: s.name):
        if s.callback_expr is None:
            continue
        try:
            number = _evaluate(s.callback_expr, parsed["constants"])
            callbacks.append((number, struct_id(s)))
            differing += lay.differs(s)
        except InteropError:
            continue  # a callback the table can't describe is passed through unchanged

    fn_lines, refused = [], {}
    for entry, ret, rattrs, params in parsed["functions"]:
        try:
            why = GUEST_OBJECT_FUNCTIONS.get(entry) or next(
                (f"passes the game's own callback object ({name})" for _a, _m, _t, name in params
                 if name in GUEST_OBJECT_PARAMS), None)
            if why:
                raise InteropError(why)
            tokens = [_return_token(ret, lay, struct_id)]
            tokens += [_param_token(attrs, mod, t, name, lay, struct_id) for attrs, mod, t, name in params]
            fn_lines.append(f"fn {entry} " + " ".join(tokens))
        except InteropError as exc:  # pehost logs "<entry> is left out: it <reason>"
            why = str(exc)
            refused[entry] = why if why.startswith(("passes", "returns")) else f"uses a type the table can't lay out ({why})"
    if not fn_lines:
        raise InteropError("NativeMethods.cs has no steam_api functions")
    declared = {line.split()[1] for line in fn_lines} | set(refused)
    accessors, undeclared = [], []
    for entry in sorted(set(required) - declared):
        if ACCESSOR.match(entry):
            accessors.append(entry)
            fn_lines.append(f"fn {entry} p")
        else:
            undeclared.append(entry)
            refused[entry] = f"isn't declared in {source_name or 'the Steamworks.NET package'}"
    lines = [FORMAT, f"source {source_name}".rstrip()] + struct_lines
    lines += [f"callback {n} {i}" for n, i in sorted(callbacks)]
    lines += sorted(fn_lines) + [f"nofn {e} {why}" for e, why in sorted(refused.items())]
    summary = {"functions": len(fn_lines), "refused_functions": sorted(set(refused) - set(undeclared)),
               "callbacks": len(callbacks), "repacked_callbacks": differing, "accessors": accessors,
               "undeclared": undeclared}
    return "\n".join(lines) + "\n", summary


def _value_token(type_name, lay, struct_id, is_return=False):
    if type_name == "void" and is_return:
        return "v"
    if type_name == "bool":
        return "u8"  # Steam's flat API takes and returns C++ bool (Steamworks.NET marshals it as I1)
    if type_name in _PRIMITIVES:
        return _PRIMITIVES[type_name]
    if type_name.split(".")[-1] in lay.p["enums"]:
        return lay.p["enums"][type_name.split(".")[-1]]
    if type_name.split(".")[-1] in lay.p["delegates"]:
        if is_return:
            raise InteropError("returns a function pointer")
        return "cb"
    s = lay.find(type_name)
    if s is not None:
        return lay.scalar_wrapper(s) or f"S{struct_id(s)}"
    return "p"  # classes (UTF8StringHandle, StringBuilder), strings, arrays: a pointer


def _return_token(ret, lay, struct_id):
    return _value_token(ret, lay, struct_id, is_return=True)


def _param_token(attrs, mod, type_name, name, lay, struct_id):
    if name.lower().startswith(("pfn", "m_pfn")):
        return "cb"
    if type_name.endswith("[]"):
        s = lay.find(type_name[:-2]) if type_name[:-2] not in _PRIMITIVES else None
        if s is not None and lay.differs(s):
            raise InteropError(f"passes an array of {s.full_name}, whose Mac layout differs")
        return "p"
    if mod in ("ref", "out", "in"):
        s = lay.find(type_name) if type_name not in _PRIMITIVES else None
        if s is not None and lay.differs(s):
            flags = " ".join(attrs)
            direction = {"out": "o", "in": "i"}.get(mod, "b")
            if mod == "ref" and "In" in re.findall(r"\b(In|Out)\b", flags) and "Out" not in flags:
                direction = "i"
            return f"R{struct_id(s)}{direction}"
        return "p"
    return _value_token(type_name, lay, struct_id)


def write_table(package_path, dst, required=()):
    """Write the table for a Steamworks.NET .unitypackage to dst. Returns the summary (see build_table)."""
    text, summary = build_table(read_package_sources(package_path), Path(package_path).name, required)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    Path(dst).write_text(text)
    return summary
