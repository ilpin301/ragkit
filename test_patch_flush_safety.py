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
from patch_flush_safety import DELIM_BRACKET_FIX, DELIM_JUNKTOK_FIX, DELIM_LABEL_FIX, DELIM_LABELKW_FIX, DELIM_PIPEGT_FIX, DELIM_PLACEHOLDER_FIX, DELIM_STUTTER_FIX, patch_file_atomic, patch_lightrag, patch_utils, patch_utils_glm, patch_utils_glm_comma, patch_utils_glm_generic  # noqa: E402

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
    f"entity{D}a{D}b<#$|>c<#~|>d",
    f"relation{D}a{D}b{D}where $<|x|$ holds",
):
    assert fix_gen(good, "#", D) == good, good

# <#=|> is still not turned into a delimiter, but as a trailing junk token of a full-count field it is cut
assert fix_gen(f"entity{D}a{D}Concept<#=|>{D}c", "#", D).split(D) == ["entity", "a", "Concept", "c"], "trailing <#=|> cut"

# stuttered <#:|> variant, and upgrade of a venv that has only the generic block
v1 = generic.replace(DELIM_STUTTER_FIX, "").replace(DELIM_BRACKET_FIX, "")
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

# bracket <[#|] variant, and upgrade of a venv without that block
v2 = generic.replace(DELIM_BRACKET_FIX, "")
assert v2 != generic and patch_utils_glm_generic(v2) == (generic, "patched"), "v2 upgrade"
B = "<[#|]"
for raw, want in (
    (f"entity{D}Unit Ball{D}Concept{B}Concept{D}description", ["entity", "Unit Ball", "Concept", "description"]),
    (f"relation{D}Unit Ball{D}R^2{B}defined in{D}description", ["relation", "Unit Ball", "R^2", "defined in", "description"]),
    (f"relation{D}A{D}B{D}illustrates{B}description", ["relation", "A", "B", "illustrates", "description"]),
    (f"relation{B}A{D}B{D}keywords{D}description", ["relation", "A", "B", "keywords", "description"]),
):
    assert fix_gen(raw, "#", D).split(D) == want, raw
for good in (
    f"entity{D}a{D}b{D}c",
    f"relation{D}a{D}b{D}[#|] x <[0,1]> <[#| y{D}a<[b] # c",
    f"text with {B} outside a record",
):
    assert fix_gen(good, "#", D) == good, good

# "placeholder" is model junk: never a description, keyword or name; upgrade of a venv without that block
v3 = generic.replace(DELIM_PLACEHOLDER_FIX, "")
assert v3 != generic and patch_utils_glm_generic(v3) == (generic, "patched"), "v3 upgrade"
H = "<#|>"
for raw in (
    f"relation{D}Polar Coordinate Transformation{D}Coordinate Transformation{H}placeholder",
    f"relation{D}Polar Coordinate Transformation{D}Coordinate Transformation{D}example of, instance of{H}placeholder",
    f"relation{D}Transformation Theorem{D}Coordinate Transformation{D}defines, characterizes{H}placeholder",
    f"entity{D}Placeholder{D}Concept{D}Desc",
):
    assert len(fix_gen(raw, "#", D).split(D)) < (4 if raw.startswith("entity") else 5), raw
assert fix_gen(f"relation{D}A{D}B{D}kw{H}Desc", "#", D).split(D) == ["relation", "A", "B", "kw", "Desc"]
assert fix_gen(f"entity{D}A{D}Concept{H}Desc", "#", D).split(D) == ["entity", "A", "Concept", "Desc"]
good = f"entity{D}a{D}Concept{D}A placeholder variable."
assert fix_gen(good, "#", D) == good

# "<#, description:" in place of the delimiter; upgrade of a venv without that block
v4 = generic.replace(DELIM_LABEL_FIX, "")
assert v4 != generic and patch_utils_glm_generic(v4) == (generic, "patched"), "v4 upgrade"
for label in ("<#, description: ", "<#,description:", "<#,  description:  "):
    rec = f"relation{D}A{D}B{D}kw{label}Desc"
    assert fix_gen(rec, "#", D).split(D) == ["relation", "A", "B", "kw", "Desc"], label
    assert fix_gen(f"entity{D}A{D}Concept{label}Desc", "#", D).split(D) == ["entity", "A", "Concept", "Desc"], label
# one more delimiter missing: stays short, no invented keywords
assert fix_gen(f"relation{D}A{D}B<#, description: Desc", "#", D).split(D) == ["relation", "A", "B", "Desc"]
for good in (
    f"relation{D}a{D}b{D}c{D}the description: x <#, y",
    f"entity{D}a{D}b{D}for i <#, description of n",
    "text <#, description: outside a record",
):
    assert fix_gen(good, "#", D) == good, good

# "<|>#|>" for every delimiter; upgrade of a venv without that block
v5 = generic.replace(DELIM_PIPEGT_FIX, "")
assert v5 != generic and patch_utils_glm_generic(v5) == (generic, "patched"), "v5 upgrade"
Q = "<|>#|>"
rel = f"relation{D}Objective Function f{Q}Aufgabe B6{Q}objective function{Q}f(x, y, z) = x² + 2y - z is the objective function."
assert fix_gen(rel, "#", D).split(D) == ["relation", "Objective Function f", "Aufgabe B6", "objective function", "f(x, y, z) = x² + 2y - z is the objective function."], "relation <|>#|>"
assert fix_gen(f"entity{D}A{Q}Concept{Q}Desc", "#", D).split(D) == ["entity", "A", "Concept", "Desc"], "entity <|>#|>"
for good in (f"entity{D}a{D}b{D}c", f"relation{D}a{D}b{D}c{D}d", f"text a{Q}b outside a record", f"relation{D}a{D}b{D}c{D}d <|> x #|> y"):
    assert fix_gen(good, "#", D) == good, good

# labelled <|keywords|> delimiter (3 pieces), junk token in a full-count field; upgrades of older venvs
v6 = generic.replace(DELIM_LABELKW_FIX, "")
v7 = generic.replace(DELIM_JUNKTOK_FIX, "")
v8 = generic.replace(DELIM_LABELKW_FIX, "").replace(DELIM_JUNKTOK_FIX, "").replace(DELIM_BRACKET_FIX, "")
for n, v in (("v6", v6), ("v7", v7), ("v8", v8)):
    assert v != generic and patch_utils_glm_generic(v) == (generic, "patched"), f"{n} upgrade"
assert patch_utils_glm_generic(generic) == (generic, "already")
rel = f"relation{D}Open-Top Rectangular Box{D}Aufgabe H2<|dimension labeling, supports|>The diagram supports the context."
assert fix_gen(rel, "#", D).split(D) == ["relation", "Open-Top Rectangular Box", "Aufgabe H2", "dimension labeling, supports", "The diagram supports the context."], "labelled keywords"
assert fix_gen(f"relation{D}A{D}B<|lacks|>desc", "#", D).split(D) == ["relation", "A", "B", "lacks", "desc"], "single-word label"
for good in (
    f"relation{D}A{D}B<|lab#el|>desc",
    f"relation{D}A{D}B<|COMPLETE|>desc",
    f"relation{D}A{D}B<|x|>y<|z|>w",  # two labels
    f"relation{D}A{D}B<|x|>",  # nothing after
    f"relation{D}A{D}<|x|>desc",  # nothing before
    f"relation{D}A{D}B<|e.g. word|>desc",  # label with '.'
    f"relation{D}A{D}B<|note: word|>desc",  # label with ':'
    f"relation{D}A{D}B<|a; b|>desc",  # label with ';'
    f"relation{D}A{D}B<|{'k' * 61}|>desc",  # label over 60 chars
    f"relation{D}A{D}{'long prose target ' * 7}<|word|>desc",  # target over 100 chars
    f"relation{D}A{D}A sentence. Then a name<|word|>desc",  # target holds a sentence end
    "text B<|lacks|>desc outside a record",
):
    assert fix_gen(good, "#", D) == good, good
# the 2-piece live case (relation without a separate target field): not converted
good = f"relation{D}Open-Top Rectangular Box<|dimension labeling|>The variable l is centered."
assert fix_gen(good, "#", D) == good, "2-piece labelled keywords"
# boundary: label of exactly 60 chars and target of exactly 100 chars still convert
assert fix_gen(f"relation{D}A{D}{'t' * 100}<|{'k' * 60}|>desc", "#", D).split(D) == ["relation", "A", "t" * 100, "k" * 60, "desc"], "labelled keywords at the limits"
rel = f"relation{D}Elevation Angle Formula{D}Arcsine Function<#,#>applies{D}desc"
assert fix_gen(rel, "#", D).split(D) == ["relation", "Elevation Angle Formula", "Arcsine Function", "applies", "desc"], "<#,#> regression"
rec = f"entity{D}Transformation Theorem For Integrals{D}Concept<#,>{D}The theorem in which the Jacobian factor appears."
assert fix_gen(rec, "#", D).split(D) == ["entity", "Transformation Theorem For Integrals", "Concept", "The theorem in which the Jacobian factor appears."], "trailing junk token"
rec = f"entity{D}Arctangent Function{D}Concept<#$|>Concept{D}The function arctan."
assert fix_gen(rec, "#", D).split(D) == ["entity", "Arctangent Function", "Concept", "The function arctan."], "junk token between copies"
assert fix_gen(f"relation{D}A{D}B{D}a<#,>{D}Desc", "#", D).split(D) == ["relation", "A", "B", "a", "Desc"], "relation keywords junk"
for good in (
    f"entity{D}A{D}Concept<#$|>Other{D}Desc",
    f"entity{D}A{D}Concept{D}Desc<#,>",
    f"entity{D}Foo<|>{D}Concept{D}desc",  # bare <|> has no '#'
    f"entity{D}Foo{D}Concept<|a|>{D}desc",  # token without '#'
):
    assert fix_gen(good, "#", D) == good, good
assert fix_gen(f"entity{D}Name<#,>{D}Concept{D}desc", "#", D).split(D) == ["entity", "Name", "Concept", "desc"], "junk token in entity name"
assert fix_gen(f"relation{D}A<#,>{D}B<#$|>B{D}kw{D}desc", "#", D).split(D) == ["relation", "A", "B", "kw", "desc"], "junk token in relation source and target"

print("OK: patcher is idempotent, syntax-clean, refuses drifted sources, and fixes spaced delimiters")
