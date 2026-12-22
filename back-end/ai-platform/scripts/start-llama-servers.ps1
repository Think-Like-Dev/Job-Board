<#
.SYNOPSIS
    Starts the two local model servers (llama.cpp) that the AI service talks to.

.DESCRIPTION
    Two processes, because llama-server serves either chat or embeddings
    (--embedding restricts it), and they are different model files:

      1. chat       -> http://localhost:9931/v1   (extraction + evaluation)
      2. embeddings -> http://localhost:9932/v1   (resume + job vectors)

    The models live outside the repository (default: %USERPROFILE%\models), so
    they can never be committed.

.EXAMPLE
    .\start-llama-servers.ps1
    .\start-llama-servers.ps1 -Threads 2
    .\start-llama-servers.ps1 -ModelsDir D:\models -ChatModel gemma-3-1b-it-Q4_K_M.gguf

.NOTES
    Stop both servers with:  Get-Process llama-server | Stop-Process
#>
[CmdletBinding()]
param(
    [string]$ModelsDir = "$env:USERPROFILE\models",
    [string]$ServerExe = "$env:USERPROFILE\llama.cpp\llama-server.exe",
    [string]$ChatModel = "qwen3.5-2b-unloop-q5_k_m.gguf",
    # The correctly converted multilingual build: an XLM-R tokenizer, so Tamil,
    # Arabic and Chinese are real tokens instead of one <unk> per character.
    # The same upstream name is also used by a build that cannot read non-Latin
    # text, so a replacement must be checked with llama-tokenize - see
    # "Embedding model files" in AI-Readme.md.
    [string]$EmbeddingModel = "multilingual-e5-small-q8_0.gguf",
    # The name the service asks for, and the cache key of every stored vector.
    # Change it whenever the file changes, or the old vectors are reused.
    [string]$EmbeddingAlias = "multilingual-e5-small-xlmr",
    [int]$ChatPort = 9931,
    [int]$EmbeddingPort = 9932,
    [int]$Threads = 6,
    # 8 192 tokens holds our 16 000-character input cap plus the answer, and
    # keeps the KV cache small enough for the 2B model beside the Docker stack.
    [int]$ContextSize = 8192
)

$ErrorActionPreference = 'Stop'

function Assert-File {
    param([string]$Path, [string]$What, [string]$Hint)

    if (-not (Test-Path -LiteralPath $Path)) {
        Write-Host ""
        Write-Host "Missing $What : $Path" -ForegroundColor Red
        Write-Host "  $Hint" -ForegroundColor Yellow
        exit 1
    }
}

Assert-File -Path $ServerExe -What 'llama-server.exe' `
    -Hint 'Download the Windows CPU build from https://github.com/ggml-org/llama.cpp/releases and unzip it, then pass -ServerExe.'

$chatModelPath = Join-Path $ModelsDir $ChatModel
$embeddingModelPath = Join-Path $ModelsDir $EmbeddingModel

Assert-File -Path $chatModelPath -What 'the chat model' `
    -Hint 'See the "Models" section of back-end/ai-platform/AI-Readme.md for the download links.'
Assert-File -Path $embeddingModelPath -What 'the embedding model' `
    -Hint 'See the "Models" section of back-end/ai-platform/AI-Readme.md for the download links.'

$logDir = Join-Path $ModelsDir 'logs'
if (-not (Test-Path -LiteralPath $logDir)) {
    New-Item -ItemType Directory -Path $logDir | Out-Null
}

function Test-Listening {
    param([int]$Port)
    return $null -ne (Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue)
}

function Wait-Ready {
    param([int]$Port, [string]$Label, [string]$LogFile)

    # The model may fail to load (a missing GGUF key, a wrong file). Do not
    # report success until the server actually answers.
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Seconds 1
        try {
            $null = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/models" -TimeoutSec 2
            Write-Host "  $Label is up on port $Port" -ForegroundColor Green
            return $true
        } catch {
            # keep waiting
        }
    }

    Write-Host "  $Label did NOT come up on port $Port" -ForegroundColor Red
    if (Test-Path -LiteralPath $LogFile) {
        Write-Host '  --- last lines of the log ---' -ForegroundColor Yellow
        Get-Content -LiteralPath $LogFile -Tail 15 | ForEach-Object { Write-Host "  $_" }
    }
    return $false
}

function Quote-CommandArgument {
    param([string]$Value)
    # Valid Windows paths/arguments never contain a quote. Backslash-escaping
    # one would not be interpreted by cmd.exe, so reject it instead.
    if ($Value.Contains('"')) {
        throw "Command arguments cannot contain a double quote: $Value"
    }
    return '"' + $Value + '"'
}

function Start-DetachedProcess {
    param(
        [string]$FilePath,
        [string[]]$ArgumentList,
        [string]$StdOutFile,
        [string]$StdErrFile,
        [string]$WorkingDirectory
    )

    # Win32_Process.Create starts the process under WmiPrvSE rather than under
    # PowerShell/this terminal, so closing the terminal does not stop it.
    # cmd.exe supplies the stdout/stderr file redirection. With `/s`, the extra
    # outer quote pair makes cmd.exe strip only those two quotes and keep every
    # argument/path quoted, so spaces and cmd metacharacters (&, (), etc.) in
    # paths stay literal.
    $pieces = @((Quote-CommandArgument $FilePath))
    foreach ($arg in $ArgumentList) {
        $pieces += (Quote-CommandArgument $arg)
    }
    $inner = ($pieces -join ' ') + ' > ' + (Quote-CommandArgument $StdOutFile) +
        ' 2> ' + (Quote-CommandArgument $StdErrFile)
    $commandLine = 'cmd.exe /d /s /c "' + $inner + '"'

    $created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine      = $commandLine
        CurrentDirectory = $WorkingDirectory
    }
    if ($created.ReturnValue -ne 0) {
        throw "Could not start $FilePath (Win32_Process.Create returned $($created.ReturnValue))"
    }
    return [int]$created.ProcessId
}

function Get-ListeningProcessId {
    param([int]$Port)
    $connection = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($null -eq $connection) {
        return $null
    }
    return [int]$connection.OwningProcess
}

function Get-ChildProcessId {
    param([int]$ParentId, [string]$Name)

    for ($i = 0; $i -lt 20; $i++) {
        $child = Get-CimInstance Win32_Process `
            -Filter "ParentProcessId = $ParentId AND Name = '$Name'" `
            -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($null -ne $child) {
            return [int]$child.ProcessId
        }
        Start-Sleep -Milliseconds 250
    }
    return $ParentId
}

$chatArgs = @(
    '-m', $chatModelPath,
    # Bind every interface: a container reaches the host through the Docker
    # gateway, not through 127.0.0.1.
    '--host', '0.0.0.0',
    '--port', "$ChatPort",
    '--ctx-size', "$ContextSize",
    '--threads', "$Threads",
    # Load the GGUF's embedded chat template so the Qwen3.5 template is used.
    '--jinja',
    # Qwen3.5 enables thinking in its template by default. Structured JSON
    # calls must answer directly, or a 2B CPU model spends the whole timeout
    # generating  thinking tokens.
    '--reasoning', 'off',
    '--alias', 'local-chat'
)
$embeddingArgs = @(
    '-m', $embeddingModelPath,
    '--host', '0.0.0.0',
    '--port', "$EmbeddingPort",
    '--threads', "$Threads",
    '--embedding',
    '--pooling', 'mean',
    '--alias', $EmbeddingAlias
)

Write-Host 'Starting the model servers...' -ForegroundColor Cyan

if (Test-Listening -Port $ChatPort) {
    Write-Host "  chat       already running on port $ChatPort - left alone" -ForegroundColor Yellow
    $chatPid = Get-ListeningProcessId -Port $ChatPort
} else {
    $chatWrapperPid = Start-DetachedProcess `
        -FilePath $ServerExe `
        -ArgumentList $chatArgs `
        -StdOutFile (Join-Path $logDir 'llama-chat.log') `
        -StdErrFile (Join-Path $logDir 'llama-chat.err.log') `
        -WorkingDirectory $ModelsDir
    $chatPid = Get-ChildProcessId -ParentId $chatWrapperPid -Name 'llama-server.exe'
    Write-Host "  chat       pid $chatPid  -> http://localhost:$ChatPort/v1" -ForegroundColor Green
    $null = Wait-Ready -Port $ChatPort -Label 'chat' -LogFile (Join-Path $logDir 'llama-chat.err.log')
    if ($null -eq $chatPid -or $chatPid -eq $chatWrapperPid) {
        $chatPid = Get-ListeningProcessId -Port $ChatPort
    }
}

if (Test-Listening -Port $EmbeddingPort) {
    Write-Host "  embeddings already running on port $EmbeddingPort - left alone" -ForegroundColor Yellow
    $embeddingPid = Get-ListeningProcessId -Port $EmbeddingPort
} else {
    $embeddingWrapperPid = Start-DetachedProcess `
        -FilePath $ServerExe `
        -ArgumentList $embeddingArgs `
        -StdOutFile (Join-Path $logDir 'llama-embeddings.log') `
        -StdErrFile (Join-Path $logDir 'llama-embeddings.err.log') `
        -WorkingDirectory $ModelsDir
    $embeddingPid = Get-ChildProcessId -ParentId $embeddingWrapperPid -Name 'llama-server.exe'
    Write-Host "  embeddings pid $embeddingPid  -> http://localhost:$EmbeddingPort/v1" -ForegroundColor Green
    $null = Wait-Ready -Port $EmbeddingPort -Label 'embeddings' -LogFile (Join-Path $logDir 'llama-embeddings.err.log')
    if ($null -eq $embeddingPid -or $embeddingPid -eq $embeddingWrapperPid) {
        $embeddingPid = Get-ListeningProcessId -Port $EmbeddingPort
    }
}

Write-Host ""
Write-Host "  chat       pid $chatPid  -> http://localhost:$ChatPort/v1" -ForegroundColor Green
Write-Host "  embeddings pid $embeddingPid  -> http://localhost:$EmbeddingPort/v1" -ForegroundColor Green
Write-Host ""
Write-Host 'The AI service (inside Docker) reaches them at:'
Write-Host "  AI_LOCAL_LLM_BASE_URL=http://host.docker.internal:$ChatPort/v1"
Write-Host "  AI_EMBEDDING_BASE_URL=http://host.docker.internal:$EmbeddingPort/v1"
Write-Host ''
Write-Host "Logs: $logDir"
Write-Host 'Stop both with:  Get-Process llama-server | Stop-Process'
