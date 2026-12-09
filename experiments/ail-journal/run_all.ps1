# Runs the journal experiments in three parallel lanes (different Groq models, so
# rate limits do not collide much), then judges every result file. Resumable: rerun
# the script after any interruption. Run from backend\ with the venv active.
param([string]$KeyFile = "..\..\groq.env", [string]$Judge = "moonshotai/kimi-k2-instruct-0905")
$ErrorActionPreference = "Continue"
$E = "..\experiments\ail-journal"
New-Item -ItemType Directory -Force "$E\results\logs" | Out-Null

$lanes = @(
  @(  # lane A: production model, held-out test set, all three pipelines
    "--set test --pipeline P0 --model openai/gpt-oss-20b",
    "--set test --pipeline P1a --model openai/gpt-oss-20b",
    "--set test --pipeline P1 --model openai/gpt-oss-20b",
    "--set test --pipeline P1 --model openai/gpt-oss-20b --retrieval dense --k 3"
  ),
  @(  # lane B: development set (comparability with the earlier study)
    "--set dev --pipeline P0 --model openai/gpt-oss-20b",
    "--set dev --pipeline P1 --model openai/gpt-oss-20b"
  ),
  @(  # lane C: other generators on the test set
    "--set test --pipeline P0 --model llama-3.3-70b-versatile",
    "--set test --pipeline P1 --model llama-3.3-70b-versatile",
    "--set test --pipeline P0 --model openai/gpt-oss-120b",
    "--set test --pipeline P1 --model openai/gpt-oss-120b"
  )
)
$jobs = @()
$i = 0
foreach ($lane in $lanes) {
  $i++
  $jobs += Start-Job -Name "lane$i" -ArgumentList (Get-Location).Path, $E, $KeyFile, $lane, $i -ScriptBlock {
    param($cwd, $E, $KeyFile, $runs, $n)
    Set-Location $cwd
    foreach ($r in $runs) {
      $argv = $r.Split(" ") + @("--key-file", $KeyFile)
      & python "$E\run_pipeline.py" @argv *>> "$E\results\logs\lane$n.log"
    }
  }
}
$jobs | Wait-Job | Out-Null
Get-ChildItem "$E\results\*.jsonl" | Where-Object { $_.Name -notmatch "judged" } | ForEach-Object {
  & python "$E\judge.py" $_.FullName --judge-model $Judge --key-file $KeyFile *>> "$E\results\logs\judge.log"
}
Write-Output "done"
