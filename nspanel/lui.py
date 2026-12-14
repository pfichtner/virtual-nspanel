"""NSPanel Lovelace UI (LUI) protocol support for the Nextion emulator.

LUI (joBr99/nspanel-lovelace-ui) does not use plain Nextion commands from the
ESP32 side. Its Berry driver wraps every payload in a custom frame

    55 BB <len:uint16 LE> <payload> <crc16-modbus:uint16 LE>      (no terminator)

and its .HMI pages run a `tmSerial` timer handler that polls the Nextion UART
receive buffer (``usize``/``u[n]`` in Protocol Reparse Mode, ``recmod=1``),
validates header/length/CRC, then dispatches on the text before the first
``~`` (``tInstruction``): ``pageType``, ``entityUpd``, ``weatherUpdate``,
``entityUpdateDetail``, ``time`` ... Each page carries its own copy of that
parser plus page-specific field->component assignments.

``nextion-tools`` implements neither reparse mode nor the ``u[...]`` buffer
instructions, so the shipped LUI .HMI's handlers are among the "unsupported
lines dropped" at bring-up and its pages never react to CustomSend payloads.
This module is the shim for that gap (Milestone 7):

* ``encode_frame``/``decode_stream`` -- the Berry wire format, byte-exact.
* ``demux_incoming`` -- split a mixed MCU->display byte stream into LUI
  frames and plain FF-terminated Nextion commands, across TCP chunk splits.
* ``LuiShim`` -- extracts each page's tmSerial instruction blocks and the
  components' touch-event code from the loaded Project and *interprets the
  supported subset* (``spstr``/``covx``/assignments/``vis``/``page``/``dim``
  and simple if/else guards) against a virtual component/global state,
  emitting the plain Nextion commands the real HMI code would have produced.
  Pure and deterministic: unit-testable without a display.
* ``normalize_outgoing`` -- repair the touch frames the partially-supported
  HMI code emits through ``printh``/``prints`` (length/CRC words stay zero
  because ``btlen``/``crcput*`` are dropped lines) back into valid frames.

Touch payloads are likewise produced by interpreting the component's own
down/up event code and harvesting its final ``tSend.txt``, falling back to
``None`` when the code sets nothing.
"""

from __future__ import annotations

import re

HEADER = b"\x55\xbb"
STARTUP_FRAME = b"\x00\x00\x00\xff\xff\xff\x88\xff\xff\xff"  # Berry screeninit trigger


# --- Berry wire format -------------------------------------------------------

def crc16_modbus(data: bytes, crc: int = 0xFFFF) -> int:
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc


def encode_frame(payload) -> bytes:
    """Berry ``encode()``: header + LE16 length + payload + LE16 CRC16-MODBUS."""
    body = payload.encode("utf-8", "ignore") if isinstance(payload, str) else bytes(payload)
    head = HEADER + len(body).to_bytes(2, "little") + body
    return head + crc16_modbus(head).to_bytes(2, "little")


def decode_stream(buf: bytes):
    """(payloads, rest): complete CRC-valid LUI payloads from a byte stream.

    Resyncs on the next header after garbage or a CRC failure, mirroring the
    Berry driver's ``split_55`` behaviour on the display side.
    """
    payloads = []
    buf = bytes(buf)
    while True:
        i = buf.find(HEADER)
        if i < 0:
            # keep a trailing lone 0x55 (half a header)
            return payloads, (b"\x55" if buf.endswith(b"\x55") else b"")
        buf = buf[i:]
        if len(buf) < 4:
            return payloads, buf
        plen = int.from_bytes(buf[2:4], "little")
        total = 4 + plen + 2
        if len(buf) < total:
            return payloads, buf
        frame = buf[:total]
        if crc16_modbus(frame[:-2]) == int.from_bytes(frame[-2:], "little"):
            payloads.append(frame[4:-2].decode("utf-8", "ignore"))
            buf = buf[total:]
        else:
            buf = buf[2:]


def demux_incoming(buf: bytes):
    """(items, rest) for a mixed MCU->display stream.

    Items are ``("lui", payload_str)`` for complete CRC-valid LUI frames and
    ``("nx", command_bytes)`` for plain FF-terminated Nextion commands.
    Incomplete tails (half a frame, half a header, unterminated command) are
    returned as ``rest`` to prepend to the next chunk.
    """
    items = []
    buf = bytes(buf)
    while buf:
        i55 = buf.find(HEADER)
        iterm = buf.find(b"\xff\xff\xff")
        if i55 == 0:
            if len(buf) < 4:
                break
            plen = int.from_bytes(buf[2:4], "little")
            total = 4 + plen + 2
            if len(buf) < total:
                break
            frame = buf[:total]
            if crc16_modbus(frame[:-2]) == int.from_bytes(frame[-2:], "little"):
                items.append(("lui", frame[4:-2].decode("utf-8", "ignore")))
            buf = buf[total:]
            continue
        if iterm >= 0 and (i55 < 0 or iterm < i55):
            items.append(("nx", buf[:iterm]))
            buf = buf[iterm + 3:]
            continue
        if i55 > 0:
            buf = buf[i55:]  # resync: drop garbage before the header
            continue
        break
    return items, buf


def normalize_outgoing(buf: bytes):
    """(repaired_bytes, rest): fix printh-emitted LUI frames.

    The partially interpreted HMI code prints ``55 BB <sys0> <text>
    <crcval>`` where the ``btlen``/``crcput*`` lines that should fill the
    length and CRC words are dropped by nextion-tools -- so ``sys0`` holds
    whatever a timer or earlier script left there (observed live: 0 *and*
    1) and ``crcval`` prints as ``00 00``. The Berry driver frames by
    length, so both words must be recomputed. Strategy per header:

    1. If the claimed length yields a CRC-valid frame, pass it through.
    2. Else the length is garbage: the payload is the text up to the
       ``00 00`` CRC-value print; re-encode it with a correct length/CRC.
       (A correct length with a zeroed CRC lands here too, at the same
       delimiter.)
    3. If another header shows up before any ``00 00``, the fragment was
       truncated mid-print; drop it and resync at the new header.

    Payloads are text, so they never contain ``00 00`` themselves. A
    trailing incomplete frame is returned as ``rest``.
    """
    out = bytearray()
    buf = bytes(buf)
    while buf:
        i = buf.find(HEADER)
        if i < 0:
            out += buf
            buf = b""
            break
        out += buf[:i]
        buf = buf[i:]
        if len(buf) < 4:
            break
        plen = int.from_bytes(buf[2:4], "little")
        if plen > 0:
            total = 4 + plen + 2
            if len(buf) >= total:
                frame = buf[:total]
                if crc16_modbus(frame[:-2]) == int.from_bytes(frame[-2:], "little"):
                    out += frame
                    buf = buf[total:]
                    continue
        j = buf.find(b"\x00\x00", 4)
        k = buf.find(HEADER, 2)
        if j >= 0 and (k < 0 or j < k):
            out += encode_frame(buf[4:j])
            buf = buf[j + 2:]
            continue
        if k >= 0:
            buf = buf[k:]  # truncated fragment: resync at the next header
            continue
        break  # incomplete: wait for the rest of the print sequence
    return bytes(out), buf


# --- Nextion script subset: parse + interpret --------------------------------
#
# Nodes are ("stmt", text) or ("if", cond, then_nodes, else_nodes).
# Only the constructs the LUI handlers/touch codes actually use are parsed;
# anything else becomes a stmt the interpreter ignores (and counts).

def _strip_comment(line: str) -> str:
    out = []
    in_str = False
    i = 0
    while i < len(line):
        ch = line[i]
        if in_str:
            out.append(ch)
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
            out.append(ch)
        elif ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
            break
        else:
            out.append(ch)
        i += 1
    return "".join(out).strip()


def _tokenize(code: str):
    toks = []
    for raw in code.splitlines():
        line = _strip_comment(raw)
        if not line:
            continue
        # split brace-only / brace-trailing forms into separate tokens
        if line == "{" or line == "}":
            toks.append(line)
        elif line == "}else{":
            toks += ["}", "else", "{"]
        elif line == "}else":
            toks += ["}", "else"]
        elif line.startswith("}else if(") or line.startswith("}else if ("):
            toks += ["}", "else", line[5:].strip()]
        elif line.startswith("else if(") or line.startswith("else if ("):
            toks += ["else", line[5:].strip()]
        elif line.endswith("{") and line.startswith("if("):
            toks.append(line[:-1].strip())
            toks.append("{")
        else:
            toks.append(line)
    return toks


def _parse_if(toks, pos):
    cond = _extract_cond(toks[pos])
    pos += 1
    then_nodes, pos = _parse_branch(toks, pos)
    else_nodes = []
    if pos < len(toks) and toks[pos] == "else":
        pos += 1
        else_nodes, pos = _parse_branch(toks, pos)
    return ("if", cond, then_nodes, else_nodes), pos


def _parse_seq(toks, pos):
    nodes = []
    while pos < len(toks):
        tok = toks[pos]
        if tok == "}":
            return nodes, pos + 1
        if tok == "else":
            return nodes, pos  # caller (if-parser) consumes it
        if tok.startswith("if(") or tok.startswith("if ("):
            node, pos = _parse_if(toks, pos)
            nodes.append(node)
            continue
        if tok == "{":
            pos += 1
            sub, pos = _parse_seq(toks, pos)
            nodes += sub
            continue
        nodes.append(("stmt", tok))
        pos += 1
    return nodes, pos


def _parse_branch(toks, pos):
    if pos >= len(toks):
        return [], pos
    if toks[pos] == "{":
        return _parse_seq(toks, pos + 1)
    if toks[pos].startswith("if(") or toks[pos].startswith("if ("):
        node, pos = _parse_if(toks, pos)
        return [node], pos
    return [("stmt", toks[pos])], pos + 1


def _extract_cond(tok: str) -> str:
    i = tok.find("(")
    depth = 0
    in_str = False
    for j in range(i, len(tok)):
        ch = tok[j]
        if in_str:
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return tok[i + 1:j]
    return tok[i + 1:]


def parse_code(code: str):
    nodes, _ = _parse_seq(_tokenize(code), 0)
    return nodes


def _find_instruction_blocks(nodes, found):
    """Collect {instruction: then-branch} from if(tInstruction.txt=="X") nodes."""
    for node in nodes:
        if node[0] != "if":
            continue
        m = re.search(r'tInstruction\.txt\s*==\s*"([^"]+)"', node[1])
        if m and m.group(1) not in found:
            found[m.group(1)] = node[2]
        _find_instruction_blocks(node[2], found)
        _find_instruction_blocks(node[3], found)
    return found


import ast as _ast

_DEFAULT_GLOBALS = {
    "sys0": 0, "sys1": 0, "par0": 0, "par1": 0, "bufferPos": 0,
    "payloadLength": 0, "recvCrc": 0, "sleepTimeout": 20, "sleepValue": 0,
    "dimValue": 40, "dimValueNormal": 100, "defaultFontColor": 65535,
    "defaultBcoColor": 6371, "featNewSliders": 0,
}
_TEMP_COMPS = {"strCommand", "tInstruction"}  # never emitted as components


def _to_int(v, default=0):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v).strip()
    if not s:
        return default
    try:
        return int(s, 0)
    except ValueError:
        try:
            return int(float(s))
        except ValueError:
            return default


def _to_str(v):
    return "" if v is None else str(v)


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


class LuiShim:
    """Interprets extracted LUI handler/touch code against virtual state."""

    def __init__(self, globals_defaults=None):
        self.globals = dict(_DEFAULT_GLOBALS)
        if globals_defaults:
            for k, v in globals_defaults.items():
                iv = _to_int(v, None)
                if iv is not None:
                    self.globals[k] = iv
        self.comp_state = {}       # (page, comp, attr) -> str|int
        self.static_attrs = {}     # (page, comp) -> {w,h,x,y}
        self.comp_names = {}       # page -> {comp: compobj}
        self.page_names = []
        self.blocks = {}           # (page, instr) -> nodes
        self.touch_code = {}       # (page, comp) -> [code, ...] down/up
        self.current_page = None
        self.last_payload = {}     # instr -> payload (for re-apply on page change)
        self.ignored = 0
        self._outbuf = b""

    # -- extraction ----------------------------------------------------------

    @classmethod
    def from_project(cls, pages, globals_defaults=None):
        shim = cls(globals_defaults)
        for pg in pages or []:
            pname = getattr(pg, "name", None)
            if not pname:
                continue
            shim.page_names.append(pname)
            shim.comp_names.setdefault(pname, {})
            for c in getattr(pg, "components", []) or []:
                cname = getattr(c, "name", None)
                if not cname:
                    continue
                shim.comp_names[pname][cname] = c
                st = {}
                attrs = getattr(c, "attrs", None)
                if isinstance(attrs, dict):
                    for k in ("w", "h", "x", "y"):
                        if k in attrs:
                            st[k] = _to_int(attrs[k])
                rect = getattr(c, "rect", None)
                if rect:
                    try:
                        st.setdefault("x", _to_int(rect[0])); st.setdefault("y", _to_int(rect[1]))
                        st.setdefault("w", _to_int(rect[2])); st.setdefault("h", _to_int(rect[3]))
                    except Exception:
                        pass
                for k in ("w", "h"):
                    if hasattr(c, k):
                        st.setdefault(k, _to_int(getattr(c, k)))
                if st:
                    shim.static_attrs[(pname, cname)] = st
                events = getattr(c, "events", None) or {}
                if cname == "tmSerial" and isinstance(events, dict) and "timer" in events:
                    code = "\n".join(events["timer"]) if isinstance(events["timer"], list) else str(events["timer"])
                    blocks = _find_instruction_blocks(parse_code(code), {})
                    for instr, nodes in blocks.items():
                        shim.blocks[(pname, instr)] = nodes
                if isinstance(events, dict):
                    codes = []
                    for evname in ("down", "up"):
                        if evname in events:
                            code = "\n".join(events[evname]) if isinstance(events[evname], list) else str(events[evname])
                            if code.strip():
                                codes.append(code)
                    if codes:
                        shim.touch_code[(pname, cname)] = codes
        return shim

    @classmethod
    def is_lui_project(cls, pages) -> bool:
        names = {getattr(p, "name", None) for p in pages or []}
        if not {"pageStartup", "screensaver", "cardEntities"} <= names:
            return False
        # a tmSerial handler carrying the 55 BB parser is the LUI signature
        for pg in pages or []:
            for c in getattr(pg, "components", []) or []:
                if getattr(c, "name", None) == "tmSerial":
                    return True
        return False

    # -- reference resolution --------------------------------------------------

    def _ref(self, token, page):
        """(kind, page, comp, attr) for a Nextion reference token."""
        token = token.strip()
        parts = token.split(".")
        if len(parts) == 3:
            return ("comp", parts[0], parts[1], parts[2])
        if len(parts) == 2:
            return ("comp", page, parts[0], parts[1])
        return ("global", None, token, None)

    def _get(self, token, page):
        kind, pg, comp, attr = self._ref(token, page)
        if kind == "global":
            return self.globals.get(comp, "")
        v = self.comp_state.get((pg, comp, attr))
        if v is None:
            v = self.static_attrs.get((pg, comp), {}).get(attr)
        if v is None:
            return "" if attr == "txt" else 0
        return v

    def _set(self, token, value, page, out, emit=True):
        kind, pg, comp, attr = self._ref(token, page)
        if kind == "global":
            if comp == "dim":
                n = _to_int(value)
                self.globals["dim"] = n
                if emit:
                    out.append(f"dim={n}")
            else:
                self.globals[comp] = value
            return
        self.comp_state[(pg, comp, attr)] = value
        if not emit or comp in _TEMP_COMPS:
            return
        target = f"{pg}.{comp}" if pg != page else comp
        if attr == "txt":
            out.append(f"{target}.txt={_quote(_to_str(value))}")
        else:
            out.append(f"{target}.{attr}={_to_int(value)}")

    @staticmethod
    def _attr_name(attr):
        return attr

    # -- expression / condition evaluation --------------------------------------

    def _operand(self, token, page):
        token = token.strip()
        if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
            return token[1:-1]
        if re.fullmatch(r"[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*", token):
            return self._get(token, page)
        return self._eval_expr(token, page)

    def _eval_expr(self, expr, page):
        expr = expr.strip()
        if not expr:
            return ""
        # string concatenation if any top-level '+' operand is a string/_txt ref
        parts = _split_top(expr, "+")
        if len(parts) > 1:
            vals = [self._operand(p, page) for p in parts]
            if any(isinstance(v, str) for v in vals):
                return "".join(_to_str(v) for v in vals)
            return sum(_to_int(v) for v in vals)
        v = self._operand(expr, page) if re.fullmatch(r"[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*", expr) else None
        if v is not None:
            return v
        if len(expr) >= 2 and expr[0] == '"' and expr[-1] == '"':
            return expr[1:-1]
        # numeric arithmetic over references
        def repl(m):
            return str(_to_int(self._get(m.group(0), page)))
        arith = re.sub(r"[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)*", repl, expr)
        arith = re.sub(r'"[^"]*"', "0", arith)
        try:
            tree = _ast.parse(arith, mode="eval")
            return int(_eval_arith(tree.body))
        except Exception:
            return _to_int(self._operand(expr, page)) if not any(c in expr for c in "+-*/%") else 0

    def _eval_cond(self, cond, page):
        cond = cond.strip()
        while cond.startswith("(") and cond.endswith(")") and _balanced_outer(cond):
            cond = cond[1:-1].strip()
        for part in _split_top(cond, "||"):
            if all(self._eval_atom(a, page) for a in _split_top(part, "&&")):
                return True
        return False

    def _eval_atom(self, atom, page):
        atom = atom.strip()
        while atom.startswith("(") and atom.endswith(")") and _balanced_outer(atom):
            atom = atom[1:-1].strip()
        for op in ("==", "!=", ">=", "<=", ">", "<"):
            i = _find_op(atom, op)
            if i > 0:
                lhs = self._operand(atom[:i], page)
                rhs = self._operand(atom[i + len(op):], page)
                ln, rn = _to_int(lhs, None), _to_int(rhs, None)
                if ln is not None and rn is not None and not (isinstance(lhs, str) and lhs.strip() and _to_int(lhs, None) is None):
                    a, b = ln, rn
                elif _looks_int(lhs) and _looks_int(rhs):
                    a, b = _to_int(lhs), _to_int(rhs)
                else:
                    a, b = _to_str(lhs), _to_str(rhs)
                return {"==": a == b, "!=": a != b, ">": a > b, "<": a < b,
                        ">=": a >= b, "<=": a <= b}[op]
        v = self._operand(atom, page)
        return bool(_to_int(v)) if _looks_int(v) else bool(_to_str(v))

    # -- statement execution -----------------------------------------------------

    def _exec_stmt(self, stmt, page, out):
        s = stmt.strip()
        if not s:
            return
        m = re.match(r'spstr\s+(.+?)\s*,\s*(.+?)\s*,\s*"((?:[^"\\]|\\.)*)"\s*,\s*(-?\d+)', s)
        if m:
            src, dst, sep, idx = m.group(1), m.group(2), m.group(3), int(m.group(4))
            parts = _to_str(self._operand(src, page)).split(sep)
            self._set(dst, parts[idx] if 0 <= idx < len(parts) else "", page, out)
            return
        m = re.match(r'covx\s+(.+?)\s*,\s*(.+?)\s*,', s)
        if m:
            src, dst = m.group(1), m.group(2)
            raw = self._operand(src, page)
            if dst.strip().endswith(".txt"):
                self._set(dst, str(_to_int(raw)), page, out)
            else:
                self._set(dst, _to_int(raw), page, out)
            return
        m = re.match(r'vis\s+([\w.]+)\s*,\s*(\d+)', s)
        if m:
            out.append(f"vis {m.group(1)},{m.group(2)}")
            return
        m = re.match(r'page\s+(.+)$', s)
        if m:
            token = m.group(1).strip()
            # a bare page name is a literal, not a global variable reference
            target = token if token in self.page_names else _to_str(self._operand(token, page))
            if target:
                out.append(f"page {target}")
                self.current_page = target
            return
        m = re.match(r'^([\w.]+)\s*(\+|-)?=\s*(.+)$', s)
        if m and not s.startswith(("if", "while")):
            dst, op, expr = m.group(1), m.group(2), m.group(3)
            val = self._eval_expr(expr, page)
            if op:
                cur = self._operand(dst, page)
                val = _to_int(cur) + _to_int(val) if op == "+" else _to_int(cur) - _to_int(val)
                if isinstance(cur, str) and not _looks_int(cur):
                    val = cur
            kind, pg, comp, attr = self._ref(dst, page)
            if kind == "comp" and attr and attr != "txt":
                val = _to_int(val)
            self._set(dst, val, page, out)
            return
        self.ignored += 1

    def _exec_nodes(self, nodes, page, out):
        for node in nodes:
            if node[0] == "stmt":
                self._exec_stmt(node[1], page, out)
            elif self._eval_cond(node[1], page):
                self._exec_nodes(node[2], page, out)
            else:
                self._exec_nodes(node[3], page, out)


    def handle(self, payload: str):
        """Execute one LUI payload; return Nextion commands (no terminators)."""
        instr = payload.split("~", 1)[0]
        page_before = self.current_page
        out = []
        self.last_payload[instr] = payload
        if page_before:
            self.comp_state[(page_before, "strCommand", "txt")] = payload
            self.comp_state[(page_before, "tInstruction", "txt")] = instr
            block = self.blocks.get((page_before, instr))
            if block is not None:
                self._exec_nodes(block, page_before, out)
                if instr in ("time", "date"):
                    self._visible_clock_sets(instr, payload, page_before, out)
        # If the block navigated (pageType), re-apply the last card payload to
        # the new page so a following entityUpd is not required to paint it.
        new_page = self.current_page
        if new_page and new_page != page_before:
            for instr2 in ("entityUpd", "weatherUpdate",
                           "entityUpdateDetail", "entityUpdateDetail2"):
                if instr2 == instr:
                    continue
                blk = self.blocks.get((new_page, instr2))
                p2 = self.last_payload.get(instr2)
                if blk is not None and p2:
                    self.comp_state[(new_page, "strCommand", "txt")] = p2
                    self._exec_nodes(blk, new_page, out)
                    if self.current_page != new_page:
                        break
        return out

    def _visible_clock_sets(self, instr, payload, page, out):
        # The HMI stores time/date on the hidden pageIcons page; its load code
        # copies them to tTime/tDate, but that copy is a dropped line in
        # nextion-tools. Mirror it here so the visible clock actually moves.
        fields = payload.split("~")
        comps = self.comp_names.get(page, {})
        if instr == "time" and len(fields) > 1 and "tTime" in comps:
            parts = fields[1].split("?")
            self._set("tTime.txt", parts[0], page, out)
            if len(parts) > 1 and "tAMPM" in comps:
                self._set("tAMPM.txt", parts[1], page, out)
        elif instr == "date" and len(fields) > 1 and "tDate" in comps:
            self._set("tDate.txt", fields[1], page, out)

    def touch_payload(self, page, comp, values=None):
        """(payload|None, commands): interpret the component's touch code.

        Seeds the virtual state from the real display values ({(comp, attr):
        value}), bumps the per-component tap counter that the HMI's vaTap
        component would hold, runs down+up code, and harvests tSend.txt.
        """
        codes = self.touch_code.get((page, comp))
        if not codes:
            return None, []
        out = []
        if values:
            for (c, a), v in values.items():
                self.comp_state[(page, c, a)] = v
        # vaTap is owned by the persistent virtual state: the touch code's
        # own `vaTap.val+=1` increments it exactly once per press, as on
        # hardware. (The adapter must not seed it from the Display, whose
        # partially-run press may already have incremented it.)
        self.comp_state[(page, "tSend", "txt")] = ""
        for code in codes:
            self._exec_nodes(parse_code(code), page, out)
        payload = _to_str(self.comp_state.get((page, "tSend", "txt"), ""))
        return (payload or None), out

    def normalize_stream(self, data: bytes) -> bytes:
        """Stateful normalize_outgoing across TCP chunk boundaries."""
        out, rest = normalize_outgoing(self._outbuf + bytes(data))
        self._outbuf = rest
        return out


def _split_top(s: str, sep: str):
    parts, depth, in_str, cur = [], 0, False, []
    i = 0
    while i < len(s):
        ch = s[i]
        if in_str:
            cur.append(ch)
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            cur.append(ch)
        elif depth == 0 and s.startswith(sep, i):
            parts.append("".join(cur))
            cur = []
            i += len(sep)
            continue
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur))
    return parts


def _balanced_outer(s: str) -> bool:
    depth = 0
    in_str = False
    for i, ch in enumerate(s):
        if in_str:
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i < len(s) - 1:
                return False
    return depth == 0


def _find_op(s: str, op: str) -> int:
    in_str = False
    i = 0
    while i <= len(s) - len(op):
        ch = s[i]
        if in_str:
            if ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif s.startswith(op, i):
            return i
        i += 1
    return -1


def _looks_int(v) -> bool:
    if isinstance(v, bool):
        return True
    if isinstance(v, (int, float)):
        return True
    s = str(v).strip()
    if not s:
        return False
    try:
        int(s, 0)
        return True
    except ValueError:
        return False


def _eval_arith(node):
    if isinstance(node, _ast.Expression):
        return _eval_arith(node.body)
    if isinstance(node, _ast.Constant):
        return _to_int(node.value)
    if isinstance(node, _ast.UnaryOp) and isinstance(node.op, _ast.USub):
        return -_eval_arith(node.operand)
    if isinstance(node, _ast.BinOp):
        a, b = _eval_arith(node.left), _eval_arith(node.right)
        if isinstance(node.op, _ast.Add):
            return a + b
        if isinstance(node.op, _ast.Sub):
            return a - b
        if isinstance(node.op, _ast.Mult):
            return a * b
        if isinstance(node.op, _ast.Mod):
            return a % b if b else 0
        if isinstance(node.op, (_ast.Div, _ast.FloorDiv)):
            return a // b if b else 0
    raise ValueError("unsupported arithmetic")
