<#
ragkit universal ingest launcher.

    ingest.ps1 -Root <base dir> -ListFile <utf8 list of PDFs> [-Merged] [-Pages N]
    ingest.ps1 -Root <base dir> -DescFile <json {name: {old, new}}>

<base dir> is any RAG base: a folder containing lightrag\ with a .env and a
docker-compose. Nothing about a specific base is baked in here -- root, port,
container, API key and embedding dim are all discovered at runtime.

Exactly one of -ListFile / -DescFile. -ListFile is always UTF-8. Paths are never
passed as bare process arguments: German filenames (Staeben, Verzerrungszustand)
mangle through the ANSI codepage.

-DescFile applies a batch of entity-description edits (enricher --collect output)
through apply_descriptions.py instead of rag_ingest.py: one graphml write, one
embed flush. An empty file exits 0 before the container is touched.

Run it detached, so the run survives the caller:
    Start-Process pwsh -ArgumentList '-NoProfile','-File','<kit>\ingest.ps1',
      '-Root','<base>','-ListFile','<list>' -WindowStyle Hidden
#>
param(
  [Parameter(Mandatory = $true)][string]$Root,
  [string]$ListFile,
  [string]$DescFile,
  [switch]$Merged,
  [int]$Pages = 10
)

$ErrorActionPreference = 'Stop'

# --- machine facts (the only two per-machine values; see bootstrap.ps1) ------
$machine = Join-Path $PSScriptRoot 'machine.ps1'
if (-not (Test-Path -LiteralPath $machine)) {
  throw "ingest.ps1: $machine is missing - run bootstrap.ps1 once on this machine"
}
. $machine
if (-not $VENV)   { throw "ingest.ps1: machine.ps1 defines no `$VENV - re-run bootstrap.ps1" }
if ($null -eq $HasCUDA) { throw "ingest.ps1: machine.ps1 defines no `$HasCUDA - re-run bootstrap.ps1" }
$python = Join-Path $VENV 'python.exe'
if (-not (Test-Path -LiteralPath $python)) { throw "ingest.ps1: no python at $python" }

# --- guards: everything that can refuse runs BEFORE the container is stopped -
# A guard that threw after the stop would skip the trailing 'docker compose
# start' and leave the base's server down until somebody noticed.
$Root = (Resolve-Path -LiteralPath $Root).Path
$baseLr = Join-Path $Root 'lightrag'
$envFile = Join-Path $baseLr '.env'
if (-not (Test-Path -LiteralPath $envFile)) { throw "ingest.ps1: $envFile not found - -Root must point at a RAG base" }

if ([bool]$ListFile -eq [bool]$DescFile) { throw "ingest.ps1: pass exactly one of -ListFile / -DescFile" }
$pdfs = @()
$descCount = 0
if ($DescFile) {
  if ($Merged) { throw "ingest.ps1: -Merged only applies to -ListFile" }
  if (-not (Test-Path -LiteralPath $DescFile)) { throw "ingest.ps1: desc file not found: $DescFile" }
  $DescFile = (Resolve-Path -LiteralPath $DescFile).Path
  try {
    $desc = Get-Content -LiteralPath $DescFile -Raw -Encoding UTF8 | ConvertFrom-Json -AsHashtable
  } catch { throw "ingest.ps1: desc file is not valid JSON: $DescFile ($($_.Exception.Message))" }
  if ($desc -isnot [System.Collections.IDictionary]) { throw "ingest.ps1: desc file top level must be an object: $DescFile" }
  $descCount = $desc.Count
  # before the stop below: nothing to write must not take the server down
  if ($descCount -eq 0) { Write-Host "ingest.ps1: nothing to apply (0 entries in $DescFile)"; exit 0 }
} else {
  if (-not (Test-Path -LiteralPath $ListFile)) { throw "ingest.ps1: list file not found: $ListFile" }
  $pdfs = @(Get-Content -LiteralPath $ListFile -Encoding UTF8 |
            ForEach-Object { $_.Trim() } |
            Where-Object { $_ -and -not $_.StartsWith('#') })
  if ($pdfs.Count -eq 0) { throw "ingest.ps1: list file is empty: $ListFile" }
  $missing = @($pdfs | Where-Object { -not (Test-Path -LiteralPath $_) })
  if ($missing) { throw "ingest.ps1: unresolvable entries in list file: $($missing -join ', ')" }
  if ($Merged -and $pdfs.Count -gt 1) {
    throw "ingest.ps1: -Merged takes exactly one source PDF, got $($pdfs.Count). Run it once per source."
  }
}

function Get-EnvValue([string]$key) {
  $line = Get-Content -LiteralPath $envFile -Encoding UTF8 | Select-String "^$key=" | Select-Object -First 1
  if ($line) { return $line.Line.Split('=', 2)[1].Trim() }
  return $null
}
# ZAI_API_KEY wins; PCM's .env carries both keys, so precedence must be fixed.
$key = Get-EnvValue 'ZAI_API_KEY'
if (-not $key) { $key = Get-EnvValue 'LLM_BINDING_API_KEY' }
if (-not $key) { throw "ingest.ps1: neither ZAI_API_KEY nor LLM_BINDING_API_KEY in $envFile" }
if (-not (Get-EnvValue 'EMBEDDING_DIM')) { throw "ingest.ps1: EMBEDDING_DIM missing from $envFile - check_vectors.py must never guess the dim" }
# Without COMPOSE_PROJECT_NAME, docker compose derives the project from the folder
# name - 'lightrag' for every base - so the stop below would hit another base's
# container. Both existing bases already set it; a new base must too.
if (-not (Get-EnvValue 'COMPOSE_PROJECT_NAME')) { throw "ingest.ps1: COMPOSE_PROJECT_NAME missing from $envFile - refusing to run docker compose against an ambiguous project" }

$LOG = Join-Path $baseLr 'LOG'
New-Item -ItemType Directory -Force -Path $LOG | Out-Null   # a brand-new base has no LOG\
$runLog = Join-Path $LOG 'ingest_run.log'

# --- environment ------------------------------------------------------------
$env:Path = "$VENV;$env:Path"
$env:NO_PROXY = '*'
$env:PYTHONIOENCODING = 'utf-8'
# unbuffered: a hard hang must not swallow the last KBs of the run log
$env:PYTHONUNBUFFERED = '1'
$env:PYTHONINTMAXSTRDIGITS = '0'
$env:MINERU_DEVICE_MODE = $(if ($HasCUDA) { 'cuda' } else { 'cpu' })
$env:TIKTOKEN_CACHE_DIR = "$env:TEMP\data-gym-cache"
$env:ZAI_API_KEY = $key
$env:RAGBASE_ROOT = $Root
# LightRAG reads its tuning knobs via os.getenv, but nothing exported the base's
# .env into this process - ragbase.env_value() only reads the file - so a value
# set there never reached the host ingest. Every run therefore used the default
# LLM_TIMEOUT=240, which caps the extract worker at 480s (llm_timeout * 2). A
# slow provider window then kills individual multimodal items: each is dropped
# whole while the run still exits 0 with a healthy-looking store. 2026-09-12:
# three equations lost from one CHEM_RAG source exactly this way.
$env:LLM_TIMEOUT = '600'   # worker cap 1200s; a value in .env overrides it below
# Embeddings: every base embeds on local Ollama with OLLAMA_NUM_PARALLEL=1, which
# serializes requests. LightRAG's embedding worker timeout (EMBEDDING_TIMEOUT * 2,
# default 60s) starts when a worker sends its request, so with the default 8 workers
# the time a batch spends queued inside Ollama counts against it; time queued in
# LightRAG's own priority queue does not. 2026-09-24: a merged source's end-of-batch
# flush embedded entities (3009) + relationships (9903) + chunks (243) at once, 8
# chunk batches passed 60s, the chunks flush failed and all 243 multimodal items fell
# back to serial reprocessing. 2 workers still keep Ollama saturated but leave the
# backlog in the untimed queue; the longer timeout covers one batch of long chunks.
$env:EMBEDDING_FUNC_MAX_ASYNC = '2'
$env:EMBEDDING_TIMEOUT = '120'   # worker cap 240s; a value in .env overrides it below
foreach ($k in @('LLM_TIMEOUT', 'MAX_ASYNC', 'MAX_ASYNC_LLM', 'EXTRACT_MAX_ASYNC_LLM',
                 'VLM_MAX_ASYNC_LLM', 'EMBEDDING_FUNC_MAX_ASYNC', 'EMBEDDING_TIMEOUT')) {
  $v = Get-EnvValue $k
  if ($v) { Set-Item -Path "env:$k" -Value $v }
}
# Each base vendors its own lightrag\lightrag\ package, which shadowed the venv
# only because the old launcher ran from the clone root. Running from the kit
# would silently swap in the venv's lightrag_hku -- a third library variant the
# three monkey-patches were never tested against.
$env:PYTHONPATH = $baseLr
$vendored = Join-Path $baseLr 'lightrag'
$pkgSource = if (Test-Path -LiteralPath $vendored) { $vendored } else { "$VENV (venv lightrag_hku - base has no vendored package)" }

# --- committed to running: stop the container -------------------------------
Set-Location -LiteralPath $baseLr
# rag_ingest.py:4-5 -- shared JSON storage, concurrent writes corrupt it.
# "already down" is the desired state, so a stop failure is only fatal if
# something is still up afterwards.
# Only the lightrag service. A vector backend (qdrant) is a SERVER: the host
# ingest talks to it, so stopping the whole project would break the ingest it
# is meant to protect. Bases with no such service behave exactly as before.
try { docker compose stop lightrag 2>&1 | Out-Null } catch { }
$stillUp = & { try { docker compose ps --status running -q lightrag 2>$null } catch { $null } }
if ($stillUp) { throw "ingest.ps1: lightrag still running after 'docker compose stop lightrag' - refusing to write to a live store" }

$what = if ($DescFile) { "desc=$DescFile entries=$descCount" } else { "files=$($pdfs.Count)" }
"=== ragkit ingest $(Get-Date -Format 's') root=$Root merged=$($Merged.IsPresent) $what" |
  Add-Content -LiteralPath $runLog -Encoding UTF8
"=== lightrag package resolves from: $pkgSource" | Add-Content -LiteralPath $runLog -Encoding UTF8

# Flush-phase safety patches, applied to whichever lightrag package the line
# above resolved to: fsync the tmp before the atomic rename (a bugcheck can
# otherwise commit the rename while the data pages are still cached, leaving an
# all-NUL graphml or vdb) and log start/done + seconds + MB for every storage
# flush (the multi-GB saves log nothing of their own, so a kill inside the flush
# used to leave a log whose last line named a storage that had already
# finished). Idempotent and re-run EVERY ingest so a pip upgrade or a fresh base
# cannot silently drop them. A non-zero exit means upstream moved and the patch
# no longer fits - a warning, not a reason to skip the ingest.
& $python (Join-Path $PSScriptRoot 'repairs\patch_flush_safety.py') *>> $runLog
if ($LASTEXITCODE -ne 0) {
  "WARNING: patch_flush_safety.py did not fit this lightrag - fsync and flush logging may be missing" |
    Add-Content -LiteralPath $runLog -Encoding UTF8
}

if ($DescFile) {
  & $python (Join-Path $PSScriptRoot 'apply_descriptions.py') $DescFile *>> $runLog
} elseif ($Merged) {
  & $python (Join-Path $PSScriptRoot 'ingest_merged.py') $pdfs[0] --pages $Pages *>> $runLog
} else {
  & $python (Join-Path $PSScriptRoot 'rag_ingest.py') @pdfs *>> $runLog
}
$ec = $LASTEXITCODE

# An ingest can exit 0 while writing NaN / all-zero vectors (corrupt embedding
# model). check_vectors.py turns that silent failure into a non-zero EXITCODE.
if ($ec -eq 0) {
  & $python (Join-Path $PSScriptRoot 'check_vectors.py') *>> $runLog
  if ($LASTEXITCODE -ne 0) { $ec = $LASTEXITCODE }
}

# A z.ai 429 burst (code 1302, the per-minute request rate) can exhaust the sub-second retry
# backoffs and permanently drop a single multimodal item - "ERROR: Error generating <kind>
# description: RetryError[...]" - while the run still finishes EXITCODE=0 with no Traceback and no
# ABORT. That item gets no VLM description, so no entities or relations ever enter the graph from
# it, and NOTHING in the store reveals it afterwards: chunks, vectors and doc status all look
# perfectly healthy. The batch-level "Error in multimodal processing" is deliberately NOT counted -
# it self-heals via "Falling back to individual multimodal processing". Failing the run here is what
# keeps the log (the error-correction pass needs it) and stops a lossy run reporting success.
if ($ec -eq 0 -and -not $DescFile) {   # description edits run no multimodal LLM calls
  $lost = @(Select-String -LiteralPath $runLog -Pattern 'Error generating .+ description: RetryError' -ErrorAction SilentlyContinue).Count
  if ($lost -gt 0) {
    "PERMANENT_MULTIMODAL_LOSSES=$lost" | Add-Content -LiteralPath $runLog -Encoding UTF8
    "$lost multimodal item(s) permanently dropped to z.ai 429. Run the error-correction pass: lower MAX_ASYNC and the per-role extract/vlm limits in .env, then delete + re-ingest the affected document(s), then re-grep." | Add-Content -LiteralPath $runLog -Encoding UTF8
    $ec = 4
  }
}

# Equations whose caption call failed are indexed LaTeX-only (see caption_llm_func), not lost,
# so this is a note for the log and deliberately leaves $ec alone.
$eqFallbacks = @(Select-String -LiteralPath $runLog -Pattern '^EQUATION_FALLBACK' -ErrorAction SilentlyContinue).Count
if ($eqFallbacks -gt 0) { "EQUATION_FALLBACKS=$eqFallbacks" | Add-Content -LiteralPath $runLog -Encoding UTF8 }

# LLM output format errors (tuple-delimiter drops): a note only, $ec untouched.
$formatErrs = @(Select-String -LiteralPath $runLog -Pattern 'LLM output format error' -ErrorAction SilentlyContinue).Count
if ($formatErrs -gt 0) { "FORMAT_ERRORS=$formatErrs" | Add-Content -LiteralPath $runLog -Encoding UTF8 }

# Quota monitor reads that failed (QUOTA_CHECK_FAILED in rag_ingest.py): a note only, $ec untouched.
$quotaFails = @(Select-String -LiteralPath $runLog -Pattern '^QUOTA_CHECK_FAILED' -ErrorAction SilentlyContinue).Count
if ($quotaFails -gt 0) { "QUOTA_CHECK_FAILURES=$quotaFails" | Add-Content -LiteralPath $runLog -Encoding UTF8 }

"EXITCODE=$ec" | Add-Content -LiteralPath $runLog -Encoding UTF8

. (Join-Path $PSScriptRoot 'notify.ps1')
if ($ec -eq 0) {
  # Archive, never delete: this log is the only record of which items the
  # mandatory post-ingest error-correction pass has to check for permanent
  # losses (see OPERATING.md). It must survive until that pass reports zero.
  if (Test-Path -LiteralPath $runLog) {
    $okStamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    $okLog = Join-Path $LOG "ingest_run.$okStamp.ok.log"
    Move-Item -LiteralPath $runLog -Destination $okLog -Force
  }
  Remove-Item -LiteralPath (Join-Path $LOG 'LAST_FAILURE.txt') -Force -ErrorAction SilentlyContinue
  Play-RagSound -Success
} else {
  $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
  $failLog = Join-Path $LOG "ingest_FAILED_$stamp.log"
  Move-Item -LiteralPath $runLog -Destination $failLog -Force
  # triage keys off the PDF list; a description batch has none, the run log says enough
  $triage = if ($DescFile) { '' } else { & $python (Join-Path $PSScriptRoot 'ingest_triage.py') --exitcode $ec $failLog @pdfs 2>&1 | Out-String }
  "EXITCODE=$ec`nWHEN=$stamp`nLOG=$failLog`n$triage" |
    Set-Content -LiteralPath (Join-Path $LOG 'LAST_FAILURE.txt') -Encoding UTF8
  Play-RagSound -Failure
}

# AUTO-CLEAN: a clean success leaves nothing to replay, so drop the LLM/VLM caches and
# the source's parse artifacts. Runs on the archived log (left untouched: the
# error-correction pass reads it) and while lightrag is still stopped (stopped at the
# top, started below), so the server never holds the cache file in memory. Never
# changes $ec.
# Any issue line in the log (permanent loss, LLM format error, regex fallback,
# EQUATION_FALLBACK, entity or relationship extraction error, complete delimiter not found, mis-prefixed relation recovery, quota check failure, worker timeout, flush-patch miss, ERROR line)
# keeps the caches and parse artifacts for the repair pass. An existing
# LOG\CLEAN_PENDING.txt marker keeps them too; a fresh issue adds a dated entry to it.
# The marker stays until the user clears it after deciding. Each outcome (done,
# SKIPPED, FAILED) is appended to the archived log and printed.
$cleanMarker = Join-Path $LOG 'CLEAN_PENDING.txt'
$issuePattern = 'Traceback|ABORT|Error generating|RetryError|STALE parse cache|LLM output format error|Using regex fallback|EQUATION_FALLBACK|QUOTA_CHECK_FAILED|Worker timeout|patch_flush_safety\.py did not fit|Entity extraction error|Relationship extraction error|Complete delimiter can not be found|Recovering mis-prefixed relation|(?-i)^ERROR'
if ($ec -eq 0 -and -not $DescFile -and $okLog) {
  try {
    $nIssue = @(Select-String -LiteralPath $okLog -Pattern $issuePattern -ErrorAction SilentlyContinue).Count
    if ($nIssue -gt 0 -or (Test-Path -LiteralPath $cleanMarker)) {
      if ($nIssue -gt 0) {
        "$(Get-Date -Format 's')  archived=$okLog  matching_lines=$nIssue" | Add-Content -LiteralPath $cleanMarker -Encoding UTF8
        $why = "$nIssue matching issue line(s)"
      } else {
        $why = 'CLEAN_PENDING.txt marker present'
      }
      $msg = "AUTO-CLEAN SKIPPED: $why; LLM/VLM caches and parse artifacts are kept, ask the user before deleting."
    } else {
      $store = Join-Path $baseLr 'data\rag_storage'
      foreach ($f in 'kv_store_llm_response_cache.json', 'vlm_caption_cache.jsonl') {
        $p = Join-Path $store $f
        if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force }
      }
      $nSrc = 0
      if ($Merged) {   # slice route names its artifacts differently, only -Merged has a work_key
        foreach ($pdf in $pdfs) {
          & $python (Join-Path $PSScriptRoot 'ingest_merged.py') --cleanup $pdf --apply 2>&1 | Out-Null
          if ($LASTEXITCODE -ne 0) { throw "ingest_merged.py --cleanup exited $LASTEXITCODE for $pdf" }
          $nSrc++
        }
      }
      $msg = "AUTO-CLEAN done: llm_cache, vlm_cache, parse artifacts ($nSrc sources)"
    }
  } catch { $msg = "AUTO-CLEAN FAILED: $($_.Exception.Message)" }
  Write-Host $msg
  Add-Content -LiteralPath $okLog -Value $msg -Encoding UTF8 -ErrorAction SilentlyContinue
}

docker compose start lightrag
exit $ec
