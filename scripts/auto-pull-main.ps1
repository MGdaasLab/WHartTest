[CmdletBinding()]
param(
    [int]$IntervalSeconds = 600,
    [string]$Remote = 'origin',
    [string]$Branch = 'main',
    [switch]$Once
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Write-Status {
    param(
        [string]$Message,
        [ConsoleColor]$Color = [ConsoleColor]::Gray
    )

    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Write-Host "[$stamp] $Message" -ForegroundColor $Color
}

function Invoke-Git {
    param(
        [Parameter(Mandatory = $true)]
        [string[]]$GitArgs
    )

    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & git @GitArgs 2>&1
    } finally {
        $ErrorActionPreference = $previousEap
    }
    $exitCode = $LASTEXITCODE
    [pscustomobject]@{
        ExitCode = $exitCode
        Output   = @($output | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) {
                $_.Exception.Message
            } else {
                $_.ToString()
            }
        })
    }
}

function Get-GitStatusEntries {
    $result = Invoke-Git -GitArgs @('status', '--porcelain=v1', '--untracked-files=all')
    if ($result.ExitCode -ne 0) {
        throw "读取 git 状态失败：$($result.Output -join ' ')"
    }

    return @($result.Output | Where-Object { $_.Trim().Length -gt 0 })
}

function Get-ConflictFiles {
    param(
        [string[]]$Entries
    )

    $conflicts = @($Entries | Where-Object {
        if ($_.Length -lt 2) {
            return $false
        }

        $x = $_[0]
        $y = $_[1]
        ($x -eq 'U' -or $y -eq 'U' -or ($x -eq 'A' -and $y -eq 'A') -or ($x -eq 'D' -and $y -eq 'D'))
    })

    return @($conflicts | ForEach-Object {
        $path = $_.Substring(3)
        if ($path -match '^(.*?)\s+->\s+(.*)$') {
            $path = $Matches[2]
        }
        $path
    })
}

function Get-BranchCommit {
    param([string]$Ref)

    $result = Invoke-Git -GitArgs @('rev-parse', '--verify', '--quiet', "$Ref^{commit}")
    if ($result.ExitCode -ne 0) {
        return $null
    }

    return @($result.Output)[0].Trim()
}

function Get-AheadBehind {
    param(
        [string]$LocalRef,
        [string]$RemoteRef
    )

    $result = Invoke-Git -GitArgs @('rev-list', '--left-right', '--count', "$LocalRef...$RemoteRef")
    if ($result.ExitCode -ne 0) {
        throw "对比 $LocalRef 和 $RemoteRef 失败：$($result.Output -join ' ')"
    }

    $parts = @($result.Output[0] -split '\s+')
    if ($parts.Count -lt 2) {
        throw "git rev-list 返回格式异常：$($result.Output -join ' ')"
    }

    [pscustomobject]@{
        Ahead  = [int]$parts[0]
        Behind = [int]$parts[1]
    }
}

function Show-PullProblem {
    param(
        [string]$Message,
        [string[]]$StatusEntries
    )

    Write-Status $Message ([ConsoleColor]::Red)

    $conflicts = Get-ConflictFiles -Entries $StatusEntries
    if ($conflicts.Count -gt 0) {
        Write-Status '检测到代码冲突，请先手动解决以下文件：' ([ConsoleColor]::Red)
        foreach ($file in $conflicts) {
            Write-Host "  - $file"
        }
        Write-Status '解决后执行：git add <文件>；继续提交前不要让本脚本自动改写工作区。' ([ConsoleColor]::Yellow)
        return
    }

    if ($StatusEntries.Count -gt 0) {
        Write-Status '当前工作区有未提交内容，已跳过自动拉取，避免覆盖或制造冲突：' ([ConsoleColor]::Yellow)
        $preview = @($StatusEntries | Select-Object -First 20)
        foreach ($entry in $preview) {
            Write-Host "  - $entry"
        }
        if ($StatusEntries.Count -gt $preview.Count) {
            Write-Host "  ... 还有 $($StatusEntries.Count - $preview.Count) 项"
        }
        Write-Status '请先 commit / stash 后，脚本会在下一轮继续尝试。' ([ConsoleColor]::Yellow)
    }
}

function Sync-Main {
    $repoCheck = Invoke-Git -GitArgs @('rev-parse', '--is-inside-work-tree')
    if ($repoCheck.ExitCode -ne 0 -or @($repoCheck.Output)[0] -ne 'true') {
        throw '当前目录不是 Git 工作区。'
    }

    $branchResult = Invoke-Git -GitArgs @('branch', '--show-current')
    if ($branchResult.ExitCode -ne 0) {
        throw "读取当前分支失败：$($branchResult.Output -join ' ')"
    }
    $currentBranch = @($branchResult.Output)[0].Trim()

    Write-Status "检查 $Remote/$Branch（当前分支：$(if ($currentBranch) { $currentBranch } else { 'detached HEAD' })）..." ([ConsoleColor]::Cyan)

    $fetch = Invoke-Git -GitArgs @('fetch', '--prune', $Remote, $Branch)
    if ($fetch.ExitCode -ne 0) {
        throw "拉取远端失败：$($fetch.Output -join ' ')"
    }

    $remoteRef = Get-BranchCommit -Ref "$Remote/$Branch"
    if (-not $remoteRef) {
        $remoteRef = Get-BranchCommit -Ref 'FETCH_HEAD'
    }
    if (-not $remoteRef) {
        throw "找不到 $Remote/$Branch 的最新提交。"
    }

    $localRef = Get-BranchCommit -Ref "refs/heads/$Branch"

    if ($currentBranch -eq $Branch) {
        $entries = Get-GitStatusEntries
        if ($entries.Count -gt 0) {
            Show-PullProblem -Message '当前就在 main，但工作区不干净。' -StatusEntries $entries
            return
        }

        if (-not $localRef) {
            throw '找不到本地 main 分支。'
        }

        $counts = Get-AheadBehind -LocalRef $localRef -RemoteRef $remoteRef
        if ($counts.Behind -eq 0) {
            if ($counts.Ahead -gt 0) {
                Write-Status "本地 main 比远端多 $($counts.Ahead) 个提交；未推送前远端没有需要拉取的内容。" ([ConsoleColor]::Yellow)
            } else {
                Write-Status 'main 已是最新。' ([ConsoleColor]::Green)
            }
            return
        }

        if ($counts.Ahead -gt 0) {
            Write-Status "本地 main 与远端分叉：本地多 $($counts.Ahead) 个提交，远端多 $($counts.Behind) 个提交；请手动 rebase / merge，不自动合并。" ([ConsoleColor]::Red)
            return
        }

        $merge = Invoke-Git -GitArgs @('merge', '--ff-only', "$Remote/$Branch")
        if ($merge.ExitCode -ne 0) {
            $entries = Get-GitStatusEntries
            Show-PullProblem -Message "更新 main 失败：$($merge.Output -join ' ')" -StatusEntries $entries
            return
        }

        Write-Status "main 已快进到 $Remote/$Branch 最新提交。" ([ConsoleColor]::Green)
        return
    }

    # 当前不在 main 时，不切换分支、不动当前工作区；只把本地 main 快进到远端。
    if (-not $localRef) {
        $create = Invoke-Git -GitArgs @('fetch', $Remote, "${Branch}:refs/heads/${Branch}")
        if ($create.ExitCode -ne 0) {
            Write-Status "创建本地 main 失败：$($create.Output -join ' ')" ([ConsoleColor]::Red)
            return
        }
        Write-Status "已基于 $Remote/$Branch 创建本地 main。" ([ConsoleColor]::Green)
        return
    }

    $mainCounts = Get-AheadBehind -LocalRef $localRef -RemoteRef $remoteRef
    if ($mainCounts.Behind -eq 0) {
        if ($mainCounts.Ahead -gt 0) {
            Write-Status "本地 main 比远端多 $($mainCounts.Ahead) 个提交；当前分支不受影响。" ([ConsoleColor]::Yellow)
        } else {
            Write-Status '本地 main 已是最新；当前分支不受影响。' ([ConsoleColor]::Green)
        }
        return
    }

    if ($mainCounts.Ahead -gt 0) {
        Write-Status "本地 main 与远端分叉：本地多 $($mainCounts.Ahead) 个提交，远端多 $($mainCounts.Behind) 个提交；请手动处理。" ([ConsoleColor]::Red)
        return
    }

    $update = Invoke-Git -GitArgs @('fetch', $Remote, "${Branch}:refs/heads/${Branch}")
    if ($update.ExitCode -ne 0) {
        Write-Status "更新本地 main 失败：$($update.Output -join ' ')。可能 main 正被另一个 worktree 使用。" ([ConsoleColor]::Red)
        return
    }

    Write-Status "本地 main 已快进到 $Remote/$Branch；当前分支工作区未被修改。" ([ConsoleColor]::Green)
}

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw '未找到 git 命令，请先安装 Git 并加入 PATH。'
}

do {
    try {
        Sync-Main
    } catch {
        Write-Status "自动拉取失败：$($_.Exception.Message)" ([ConsoleColor]::Red)
    }

    if ($Once) {
        break
    }

    if ($IntervalSeconds -lt 1) {
        throw 'IntervalSeconds 必须大于等于 1。'
    }

    Start-Sleep -Seconds $IntervalSeconds
} while ($true)
