"""Apply ragkit's six patches to a lightrag package, idempotently.

    python repairs/patch_flush_safety.py [<lightrag package dir> ...]

With no arguments it patches the venv's installed ``lightrag`` package plus, if
RAGBASE_ROOT is set and that base carries a vendored clone, the base's
``lightrag/lightrag``. ingest.ps1 runs it on every ingest, so a pip upgrade or a
fresh base cannot silently drop the patches.

Patch 1 - file_atomic.py: fsync the tmp before ``os.replace``. Without it NTFS
can commit the rename on a bugcheck while the data pages are still cached, and
the destination comes back as a full-length run of NUL bytes (seen on graphml
and vdb_entities after the 2026-08 BSOD).

Patch 2 - lightrag.py: log start/done + seconds + megabytes for every storage
flush. The heavy saves log nothing of their own, so a process killed inside the
flush left a log whose last line named a storage that had already finished -
the 2026-09-08 crash looked like a graphml failure and was not one.

Patch 3 - utils.py: ``fix_tuple_delimiter_corruption`` also repairs whitespace
inside the tuple delimiter (``<|# |>``, ``<| #|>``). Upstream has no rule for it,
so the record splits short and the whole entity/relation is dropped with "LLM
output format error; found 3/4 fields" - 61 drops (3.3%) on CHEM_RAG 329-340,
2026-10-23.

Patch 4 - utils.py (patch_utils_glm, a second utils.py row): repairs mistyped
tuple delimiters the GLM extractor emits - ``<#/|>``, ``<//#|>``, ``<#@>>``,
``<#/#>``, ``<|#3|>`` - so the record keeps its four fields instead of being dropped
with "LLM output format error". Evidence: 63 format-error lines on MATH_RAG
Mathematik_Buch-055-066, 2026-11-30, model glm-5.4; ``<|#3|>`` also seen in MECH_RAG logs.

Patch 5 - utils.py (patch_utils_glm_comma, a third utils.py row): repairs
``<#,|>`` (comma where the leading pipe belongs). ``<#=|>`` is deliberately left
alone: it occurs as a stutter inside a type field, so converting it would split a
valid record into too many fields.

Patch 6 - utils.py (patch_utils_glm_generic, a fourth utils.py row): generic
repair that runs after every other normalization. Only for an entity/relation
record that is k fields short (and would be dropped anyway): if exactly k
delimiter-like junk tokens exist, each becomes the tuple delimiter, else the
record is left alone. Evidence: 74 format-error lines, 37 relations missing,
MATH_RAG Math3-03, 2026-12-10; variants ``<#$|>``, ``<|#$|>``, bare ``<|``. It also
repairs future unknown variants of this family. Patch 6 also collapses the
stuttered ``<#:|>`` variant (``Concept<#:|>Concept``, also with duplicated real
fields) before the generic count (MATH_RAG Math3-04, 2026-12-10). ``<[#|]`` is
rewritten to ``<#:|>`` first, so the same two repairs cover it. ``<#, description:``
(label in place of ``|>``, MATH_RAG 2026-12-14) becomes the delimiter in entity/relation
records; a record that is still short stays dropped. ``<|>#|>`` (every delimiter of an
entity/relation record written that way, MATH_RAG 2026-12-16) becomes the delimiter first. A relation whose keywords field is written as a label
(``tgt<|label|>description``, 3 pieces) gets the label as its keywords field. A junk
token inside a full-count field (``Concept<#,>``, ``Concept<#$|>Concept``) is cut when
it trails or sits between copies of the same text; the record-type and description
fields are never touched.

Exit 0 if every target ends up patched (or already was), 1 if an anchor was not
found - upstream moved and the patch needs re-fitting. Never partially writes:
a file is rewritten only when every anchor for it matched.
"""

from __future__ import annotations

import os
import sys

FSYNC_HELPER = '''def _fsync_file(path: str, workspace: str) -> None:
    """Force ``path``'s data to stable storage before the rename.

    ``os.replace`` orders only the *metadata* change. On a bugcheck or power
    loss NTFS can commit the rename while the tmp's data pages are still in
    the cache - the destination then comes back as a full-length run of NUL
    bytes (observed here on graphml and vdb_entities after the 2026-08 BSOD).

    Best-effort: a failed fsync is logged, not raised, so a filesystem that
    cannot flush never blocks the write. O_RDWR because Windows'
    ``_commit`` needs a writable handle.
    """
    try:
        fd = os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        logger.warning(f"[{workspace}] fsync of {path} failed: {exc}")


'''

FLUSH_ONE = '''        def _storage_path(storage_inst):
            for attr in ("_client_file_name", "_graphml_xml_file", "_file_name"):
                path = getattr(storage_inst, attr, None)
                if path:
                    return path
            return None

        async def _flush_one(storage_inst) -> None:
            # Wrap each flush so a failure carries the driver name + namespace.
            # The pipeline uses this to abort the batch with an actionable
            # reason instead of misattributing a shared-buffer flush error to
            # whichever document happened to trigger index_done_callback.
            #
            # The start/done lines are load-bearing for crash forensics: the
            # heavy saves (a multi-GB vector store) log nothing of their own,
            # so a process killed inside the flush left a log whose last line
            # named a *different* storage that had already finished writing.
            name = type(storage_inst).__name__
            namespace = getattr(storage_inst, "final_namespace", None) or getattr(
                storage_inst, "namespace", ""
            )
            logger.info(f"Flush start: {name}[{namespace}]")
            started = time.perf_counter()
            try:
                await cast(StorageNameSpace, storage_inst).index_done_callback()
            except Exception as e:
                raise IndexFlushError(name, namespace, e) from e
            path = _storage_path(storage_inst)
            try:
                size_mb = os.path.getsize(path) / 2**20 if path else 0.0
            except OSError:
                size_mb = 0.0
            logger.info(
                f"Flush done: {name}[{namespace}] "
                f"{time.perf_counter() - started:.1f}s {size_mb:.1f} MB"
            )
'''

_REAP = "def reap_orphan_tmp_files("
_WRITE_FN = "        write_fn(tmp)\n        _preserve_mode("
_FLUSH_START = "        async def _flush_one(storage_inst) -> None:"
_FLUSH_END = ") from e\n"
_DELIM_ANCHOR = (
    "    # Escape the delimiter core for regex use\n"
    "    escaped_delimiter_core = re.escape(delimiter_core)\n"
)
DELIM_WS_FIX = r'''
    # ragkit: whitespace inside the delimiter (<|# |>, <| #|>) -> <|#|>
    record = re.sub(
        rf"<\s*\|\s*{escaped_delimiter_core}\s*\|\s*>",
        tuple_delimiter,
        record,
    )
'''


def patch_file_atomic(src: str) -> tuple[str, str]:
    """Return (new_source, status) for file_atomic.py."""
    if "_fsync_file" in src:
        return src, "already"
    if _REAP not in src or _WRITE_FN not in src:
        return src, "anchor-missing"
    src = src.replace(_REAP, FSYNC_HELPER + _REAP, 1)
    src = src.replace(
        _WRITE_FN,
        "        write_fn(tmp)\n        _fsync_file(tmp, workspace)\n        _preserve_mode(",
        1,
    )
    return src, "patched"


def patch_lightrag(src: str) -> tuple[str, str]:
    """Return (new_source, status) for lightrag.py."""
    if "Flush start:" in src:
        return src, "already"
    start = src.find(_FLUSH_START)
    if start == -1:
        return src, "anchor-missing"
    end = src.find(_FLUSH_END, start)
    if end == -1:
        return src, "anchor-missing"
    end += len(_FLUSH_END)
    return src[:start] + FLUSH_ONE + src[end:], "patched"


def patch_utils(src: str) -> tuple[str, str]:
    """Return (new_source, status) for utils.py."""
    if "ragkit: whitespace inside the delimiter" in src:
        return src, "already"
    if src.count(_DELIM_ANCHOR) != 1:
        return src, "anchor-missing"
    return src.replace(_DELIM_ANCHOR, _DELIM_ANCHOR + DELIM_WS_FIX, 1), "patched"


DELIM_GLM_FIX = r'''
    # ragkit: glm delimiter variants (<#/|>, <//#|>, <#@>>, <#/#>, <|#3|>) -> tuple_delimiter
    _glm_variant = re.compile(
        r"(?:<[|/\\@]{0,3}" + escaped_delimiter_core + r"(?:[|/\\@]|" + escaped_delimiter_core
        + r"){0,3}>+|<\|" + escaped_delimiter_core + r"\d\|>)+"
    )

    def _glm_fix(m):
        text = m.group(0)
        return text if not text.replace(tuple_delimiter, "") else tuple_delimiter

    record = _glm_variant.sub(_glm_fix, record)
'''


def patch_utils_glm(src: str) -> tuple[str, str]:
    """Return (new_source, status) for utils.py: GLM delimiter variants (separate from patch_utils)."""
    if "ragkit: glm delimiter variants" in src:
        return src, "already"
    if src.count(_DELIM_ANCHOR) != 1:
        return src, "anchor-missing"
    return src.replace(_DELIM_ANCHOR, _DELIM_ANCHOR + DELIM_GLM_FIX, 1), "patched"


DELIM_GLM_COMMA_FIX = r'''
    # ragkit: glm comma delimiter (<#,|>) -> tuple_delimiter
    record = re.sub(rf"<{escaped_delimiter_core},\|>", tuple_delimiter, record)
'''


def patch_utils_glm_comma(src: str) -> tuple[str, str]:
    """Return (new_source, status) for utils.py: GLM comma delimiter (own marker)."""
    if "ragkit: glm comma delimiter" in src:
        return src, "already"
    if src.count(_DELIM_ANCHOR) != 1:
        return src, "anchor-missing"
    return src.replace(_DELIM_ANCHOR, _DELIM_ANCHOR + DELIM_GLM_COMMA_FIX, 1), "patched"


_TAIL_ANCHOR = r'''        rf"\|\|{escaped_delimiter_core}\|\|",
        tuple_delimiter,
        record,
    )

    return record
'''

DELIM_GENERIC_FIX = r'''    # ragkit: generic short-record delimiter repair
    _expected = 4 if record.startswith("entity") else 5 if record.startswith("relation") else 0
    _pieces = record.split(tuple_delimiter)
    _short = _expected - len(_pieces)
    if _short > 0:
        # <non-letters with # or |>, or a cut-off "<|word" (not LaTeX $<|x|$, not <|COMPLETE)
        _junk = re.compile(
            r"<(?=(?:(?![^\W\d_])[^\s<>]){0,7}[#|])(?:(?![^\W\d_])[^\s<>]){1,8}>+"
            r"|<\|(?=[^\W\d_])(?!COMPLETE)(?=[^|<>]*\Z)"
        )
        if sum(len(_junk.findall(p)) for p in _pieces) == _short:
            record = tuple_delimiter.join(_junk.sub(lambda m: tuple_delimiter, p) for p in _pieces)

'''


# must run before the generic repair, which would otherwise count a stutter as a missing delimiter
DELIM_STUTTER_FIX = r'''    # ragkit: stuttered <#:|> delimiter
    _dup = f"<{delimiter_core}:|>"
    _n = 4 if record.startswith("entity") else 5 if record.startswith("relation") else 0
    if _n and _dup in record:
        _f = record.split(tuple_delimiter)
        if len(_f) >= _n:
            # enough fields: copies are junk, keep the first (description stays as is)
            _g = [p.split(_dup)[0] for p in _f[:-1]] + _f[-1:]
            if len(_g) > _n:
                _g = [p for i, p in enumerate(_g) if i == 0 or p != _g[i - 1]]
            if len(_g) == _n:
                record = tuple_delimiter.join(_g)
        else:
            # short: drop only repeats (the last may be cut off), the generic repair does the rest
            _g = []
            for p in _f:
                _kept = []
                for s in p.split(_dup):
                    if not (_kept and (_kept[-1] + _dup).startswith(s)):
                        _kept.append(s)
                _g.append(_dup.join(_kept))
            record = tuple_delimiter.join(_g)

'''

# rewritten to the <#:|> form so the two blocks below handle it (stutter or missing delimiter)
DELIM_BRACKET_FIX = r'''    # ragkit: bracket <[#|] delimiter
    if record.startswith(("entity", "relation")):
        record = record.replace(f"<[{delimiter_core}|]", f"<{delimiter_core}:|>")

'''

DELIM_LABEL_FIX = r'''    # ragkit: labelled <#, description: delimiter
    if record.startswith(("entity", "relation")):
        record = re.sub(rf"<{escaped_delimiter_core},\s*description:\s*", lambda m: tuple_delimiter, record)

'''

# a full-count record with a "placeholder" field is model junk: remove the field so it is dropped as short
DELIM_PLACEHOLDER_FIX = r'''    # ragkit: placeholder field
    _n = 4 if record.startswith("entity") else 5 if record.startswith("relation") else 0
    _f = record.split(tuple_delimiter)
    if _n and len(_f) == _n:
        record = tuple_delimiter.join(p for p in _f if p.strip().lower() != "placeholder")

'''

# the model writes <|>#|> for every delimiter of a record; the generic repair would only fix the <|> part and leave "#|>" junk
DELIM_PIPEGT_FIX = r'''    # ragkit: pipe-gt delimiter
    if record.startswith(("entity", "relation")):
        record = record.replace(f"<|>{delimiter_core}|>", tuple_delimiter)

'''

# the model writes "tgt<|keywords|>description" (3 pieces) for a relation; the label is the keywords field
DELIM_LABELKW_FIX = r'''    # ragkit: labelled <|keywords|> delimiter
    _f = record.split(tuple_delimiter)
    if record.startswith("relation") and len(_f) == 3:
        _m = list(re.finditer(r"<\|([^\W\d_][^|<>#]{0,80})\|>", _f[2]))
        if len(_m) == 1 and _m[0].group(1).strip() != "COMPLETE":
            _pre, _post = _f[2][: _m[0].start()], _f[2][_m[0].end() :]
            _lab = _m[0].group(1).strip()
            # label must look like a keyword phrase, the target like a name: else it is prose with a stray <|word|>
            if _pre.strip() and _post.strip() and len(_lab) <= 60 and not re.search(r"[.:;]", _lab) and len(_pre.strip()) <= 100 and ". " not in _pre.strip():
                record = tuple_delimiter.join(_f[:2] + [_pre, _m[0].group(1).strip(), _post])

'''

# a junk token in a full-count field (trailing, or between two copies of the same text) is cut; never the type or description field
DELIM_JUNKTOK_FIX = r'''    # ragkit: junk token inside a full-count field
    _n = 4 if record.startswith("entity") else 5 if record.startswith("relation") else 0
    _f = record.split(tuple_delimiter)
    if _n and len(_f) == _n:
        _tok = re.compile(r"<(?=(?:(?![^\W\d_])[^\s<>]){0,7}#)(?:(?![^\W\d_])[^\s<>]){1,8}>+")
        for _i in range(1, _n - 1):
            _p = _tok.split(_f[_i])
            if len(_p) > 1 and all(x in ("", _p[0]) for x in _p[1:]):
                _f[_i] = _p[0]
        record = tuple_delimiter.join(_f)

'''

_PIPEGT_MARK = "    # ragkit: pipe-gt delimiter\n"
_PLACEHOLDER_MARK = "    # ragkit: placeholder field\n"
_LABEL_MARK = "    # ragkit: labelled <#, description: delimiter\n"
_BRACKET_MARK = "    # ragkit: bracket <[#|] delimiter\n"
_STUTTER_MARK = "    # ragkit: stuttered <#:|> delimiter\n"
_GENERIC_MARK = "    # ragkit: generic short-record delimiter repair\n"
_LABELKW_MARK = "    # ragkit: labelled <|keywords|> delimiter\n"
_JUNKTOK_MARK = "    # ragkit: junk token inside a full-count field\n"


def patch_utils_glm_generic(src: str) -> tuple[str, str]:
    """Return (new_source, status) for utils.py: label + bracket + labelled-keywords + stutter + generic + junk-token + placeholder repair (end of the fixer).

    Also upgrades a source that carries only some of these blocks.
    """
    if all(m in src for m in (_BRACKET_MARK, _PLACEHOLDER_MARK, _LABEL_MARK, _PIPEGT_MARK, _LABELKW_MARK, _JUNKTOK_MARK)):
        return src, "already"
    if _GENERIC_MARK not in src:
        if src.count(_TAIL_ANCHOR) != 1:
            return src, "anchor-missing"
        head = _TAIL_ANCHOR[: -len("    return record\n")]
        src = src.replace(_TAIL_ANCHOR, head + DELIM_GENERIC_FIX + "    return record\n", 1)
    if _STUTTER_MARK not in src:
        src = src.replace(_GENERIC_MARK, DELIM_STUTTER_FIX + _GENERIC_MARK, 1)
    if _LABELKW_MARK not in src:
        src = src.replace(_STUTTER_MARK, DELIM_LABELKW_FIX + _STUTTER_MARK, 1)
    if _BRACKET_MARK not in src:
        src = src.replace(_LABELKW_MARK, DELIM_BRACKET_FIX + _LABELKW_MARK, 1)
    if _LABEL_MARK not in src:
        src = src.replace(_BRACKET_MARK, DELIM_LABEL_FIX + _BRACKET_MARK, 1)
    if _PIPEGT_MARK not in src:
        src = src.replace(_LABEL_MARK, DELIM_PIPEGT_FIX + _LABEL_MARK, 1)
    if _PLACEHOLDER_MARK not in src:
        # after the generic repair's last statement, so it sees the repaired fields
        end = src.index("    return record\n", src.index(_GENERIC_MARK))
        src = src[:end] + DELIM_PLACEHOLDER_FIX + src[end:]
    if _JUNKTOK_MARK not in src:
        src = src.replace(_PLACEHOLDER_MARK, DELIM_JUNKTOK_FIX + _PLACEHOLDER_MARK, 1)
    return src, "patched"


TARGETS = (
    ("file_atomic.py", patch_file_atomic),
    ("lightrag.py", patch_lightrag),
    ("utils.py", patch_utils),
    ("utils.py", patch_utils_glm),
    ("utils.py", patch_utils_glm_comma),
    ("utils.py", patch_utils_glm_generic),
)


def apply_to_package(pkg_dir: str) -> bool:
    """Patch every TARGETS file in ``pkg_dir``. True if the package is fully patched."""
    ok = True
    for name, fn in TARGETS:
        path = os.path.join(pkg_dir, name)
        if not os.path.isfile(path):
            print(f"flush-safety: {path}: MISSING")
            ok = False
            continue
        with open(path, encoding="utf-8") as f:
            src = f.read()
        new_src, status = fn(src)
        if status == "patched":
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(new_src)
        elif status == "anchor-missing":
            ok = False
        print(f"flush-safety: {path}: {status}")
    return ok


def default_targets() -> list[str]:
    import lightrag  # the package the ingest will actually import

    found = [os.path.dirname(os.path.abspath(lightrag.__file__))]
    root = os.environ.get("RAGBASE_ROOT")
    if root:
        vendored = os.path.join(root, "lightrag", "lightrag")
        if os.path.isdir(vendored) and vendored not in found:
            found.append(vendored)
    return found


if __name__ == "__main__":
    targets = sys.argv[1:] or default_targets()
    sys.exit(0 if all([apply_to_package(t) for t in targets]) else 1)
