"""Check repairs/patch_flush_safety.py on synthetic sources.

    python test_patch_flush_safety.py

Guards the patcher that ingest.ps1 runs against every lightrag package before
every ingest: it must be idempotent (a second run must not double-insert), it
must produce syntactically valid Python, and it must REFUSE (anchor-missing,
non-zero exit) instead of half-patching when upstream moves the code.
"""

import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "repairs"))
from patch_flush_safety import DELIM_STUTTER_FIX, patch_file_atomic, patch_lightrag, patch_utils, patch_utils_glm, patch_utils_glm_comma, patch_utils_glm_generic  # noqa: E402

FILE_ATOMIC = '''import os
logger = None


def tmp_path_for(file_name):
    return file_name + ".tmp"


def reap_orphan_tmp_files(file_name, workspace="_"):
    pass


def atomic_write(file_name, write_fn, workspace="_"):
    tmp = tmp_path_for(file_name)
    try:
        write_fn(tmp)
        _preserve_mode(tmp, file_name, workspace)
        os.replace(tmp, file_name)
    except BaseException:
        raise
'''

LIGHTRAG = '''class LightRAG:
    async def _flush_storages(self, storages: list) -> None:
        """Doc."""

        async def _flush_one(storage_inst) -> None:
            # Wrap each flush so a failure carries the driver name + namespace.
            try:
                await cast(StorageNameSpace, storage_inst).index_done_callback()
            except Exception as e:
                namespace = getattr(storage_inst, "final_namespace", None) or getattr(
                    storage_inst, "namespace", ""
                )
                raise IndexFlushError(type(storage_inst).__name__, namespace, e) from e

        results = await asyncio.gather(*[_flush_one(i) for i in storages])
        return results
'''

UTILS = '''import re


def fix_tuple_delimiter_corruption(record, delimiter_core, tuple_delimiter):
    if not record or not delimiter_core or not tuple_delimiter:
        return record

    # Escape the delimiter core for regex use
    escaped_delimiter_core = re.escape(delimiter_core)

    record = re.sub(rf"<\\|?{escaped_delimiter_core}\\|?>", tuple_delimiter, record)

    record = re.sub(
        rf"\\|\\|{escaped_delimiter_core}\\|\\|",
        tuple_delimiter,
        record,
    )

    return record
'''

for name, fn, src, marker in (
    ("file_atomic", patch_file_atomic, FILE_ATOMIC, "_fsync_file(tmp, workspace)"),
    ("lightrag", patch_lightrag, LIGHTRAG, "Flush start:"),
    ("utils", patch_utils, UTILS, "ragkit: whitespace inside the delimiter"),
    ("utils_glm", patch_utils_glm, UTILS, "ragkit: glm delimiter variants"),
    ("utils_glm_comma", patch_utils_glm_comma, UTILS, "ragkit: glm comma delimiter"),
    ("utils_glm_generic", patch_utils_glm_generic, UTILS, "ragkit: generic short-record delimiter repair"),
):
    once, status = fn(src)
    assert status == "patched", f"{name}: first pass returned {status}"
    assert marker in once, f"{name}: patch marker missing"
    compile(once, f"<{name}>", "exec")

    twice, status = fn(once)
    assert status == "already", f"{name}: second pass returned {status}"
    assert twice == once, f"{name}: second pass changed the file"
    assert once.count(marker) == 1, f"{name}: marker inserted twice"

    drifted = src.replace("write_fn(tmp)", "write_fn(TMP)").replace(
        "async def _flush_one(storage_inst) -> None:", "async def _flush_one(inst):"
    ).replace("re.escape(delimiter_core)", "re.escape(core)").replace("    return record\n", "    return rec\n")
    moved, status = fn(drifted)
    assert status == "anchor-missing", f"{name}: drifted source returned {status}"
    assert moved == drifted, f"{name}: drifted source was modified anyway"

# the real lightrag.py keeps the tail after _flush_one intact
patched, _ = patch_lightrag(LIGHTRAG)
assert "asyncio.gather" in patched and "return results" in patched, "tail lost"

# the patched fixer repairs whitespace variants and leaves good records alone
combined_pre, st = patch_utils(UTILS)
assert st == "patched", st
combined, st = patch_utils_glm(combined_pre)
assert st == "patched", f"glm patch returned {st}"
ns = {}
exec(combined, ns)
fix = ns["fix_tuple_delimiter_corruption"]
D = "<|#|>"
for variant in ("<#/|><#/#>", "<#/|>", "<//#|>", "<#@>>", "<#/#>", "<|#3|>"):
    assert fix(f"T{variant}d", "#", D) == f"T{D}d", variant
for good in ("T<|#|>d", "e<|#|><|#|>f", "a < b # c > d", "<|COMPLETE|>", "$a<b$ and $c>d$", "<td>#1</td>"):
    assert fix(good, "#", D) == good, good
rec = "entity<|#|>Unit Circle<|#|>Concept<#@>>A circular arc splits into exactly 4 fields"
assert len(fix(rec, "#", D).split(D)) == 4, "record with <#@>> is not 4 fields"
for bad in ("<|# |>", "<| #|>", "<| # |>", "< |#| >"):
    rec = f"entity{D}BaSO4{D}NaturalObject{bad}Sparingly soluble salt"
    assert fix(rec, "#", D).split(D) == ["entity", "BaSO4", "NaturalObject", "Sparingly soluble salt"], bad
good = f"entity{D}a{D}b{D}c"
assert fix(good, "#", D) == good, "good record changed"
assert fix("pH < 7 | # 3 |", "#", D) == "pH < 7 | # 3 |", "plain text changed"

# comma variant: applied on top of patches 3 and 4, as on an installed utils.py
full, st = patch_utils_glm_comma(combined)
assert st == "patched", f"comma patch returned {st}"
ns_full = {}
exec(full, ns_full)
fix_full = ns_full["fix_tuple_delimiter_corruption"]
rec = f"relation{D}A{D}B{D}keywords<#,|>description"
assert len(fix(rec, "#", D).split(D)) == 4, "older patches already split the comma variant"
assert fix_full(rec, "#", D).split(D) == ["relation", "A", "B", "keywords", "description"], "comma variant"
for good in (f"entity{D}a{D}b{D}c", f"relation{D}a{D}b{D}c{D}d", "a < b #, c > d", f"entity{D}a{D}Concept<#=|>{D}c"):
    assert fix_full(good, "#", D) == good, good

# generic short-record repair, on top of patches 3-5
generic, st = patch_utils_glm_generic(full)
assert st == "patched", f"generic patch returned {st}"
assert patch_utils_glm_generic(generic) == (generic, "already")
ns_gen = {}
exec(generic, ns_gen)
fix_gen = ns_gen["fix_tuple_delimiter_corruption"]
for variant in ("<#$|>", "<|#$|>", "<#~~|>"):
    rec = f"entity{D}Name{D}Concept{variant}Description"
    assert len(fix_full(rec, "#", D).split(D)) == 3, variant
    assert fix_gen(rec, "#", D).split(D) == ["entity", "Name", "Concept", "Description"], variant
rec = f"relation{D}A{D}B<|keywords{D}desc"
assert len(fix_full(rec, "#", D).split(D)) == 4
assert fix_gen(rec, "#", D).split(D) == ["relation", "A", "B", "keywords", "desc"], "bare <|"
for good in (
    "<|COMPLETE|>",
    f"relation{D}a{D}b{D}c{D}where $|x|<|y|$ holds",
    f"entity{D}a{D}Concept<#=|>{D}c",
    f"entity{D}a{D}b<#$|>c<#~|>d",
    f"relation{D}a{D}b{D}where $<|x|$ holds",
):
    assert fix_gen(good, "#", D) == good, good

# stuttered <#:|> variant, and upgrade of a venv that has only the generic block
v1 = generic.replace(DELIM_STUTTER_FIX, "")
assert v1 != generic and patch_utils_glm_generic(v1) == (generic, "patched"), "v1 upgrade"
S = "<#:|>"
for raw, want in (
    (f"entity{D}A{S}A{D}Concept{S}Concept{S}Concept{D}Desc", ["entity", "A", "Concept", "Desc"]),
    (f"entity{D}M{D}T{S}T{D}T{S}T{D}T{D}Desc", ["entity", "M", "T", "Desc"]),
    (f"relation{D}A{D}B{S}B{D}x, y{S}y{S}x{D}Desc", ["relation", "A", "B", "x, y", "Desc"]),
    (f"relation{D}A{D}B{D}kw{S}kw{S}Desc", ["relation", "A", "B", "kw", "Desc"]),
    (f"entity{D}A{D}Concept{S}Desc", ["entity", "A", "Concept", "Desc"]),
):
    assert fix_gen(raw, "#", D).split(D) == want, raw
# never turn a copy into a field; a cut-off runaway record without description stays dropped
for raw in (
    f"relation{D}A{D}B{S}B{D}Desc",
    f"relation{D}A{D}B{D}" + f"kw{S}" * 2000 + "kw<#:|",
    f"relation{D}A{D}B{D}" + f"kw{S}" * 2000 + "k",
    f"relation{D}A{D}B{D}" + f"x{S}y{S}" * 500,
):
    assert len(fix_gen(raw, "#", D).split(D)) != 5, raw[:60]

print("OK: patcher is idempotent, syntax-clean, refuses drifted sources, and fixes spaced delimiters")
