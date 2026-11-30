# dmx-relay.ps1 - stdio MCP server that relays JSON-RPC lines both ways over the central dmx server's named
# pipe \\<server>\pipe\dmx-docs-<world> (Windows file sharing signs the logged-on user in; the pipe is opened
# at identification level: the server can read who we are, never act as us), and carries out on this PC the
# actions the server hands back (DMX-RELAY markers: save an image, open a document).
# Windows PowerShell 5.1, no modules. stdout carries JSON-RPC lines only; diagnostics go to stderr.
param(
    [string]$Server = 'dmx-ws-vm01',
    [string]$World,
    [string]$PipePrefix = 'dmx-docs-',                # test hook
    [string]$ExportDir = 'C:\dmx-rag\exports',
    [string]$OpenWith = '',
    [string]$AllowedHosts = $env:DMX_ALLOWED_HOSTS,   # UNC hosts a document may be opened from (empty = none)
    [switch]$WhoAmI
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Web.Extensions
$json = New-Object System.Web.Script.Serialization.JavaScriptSerializer
$json.MaxJsonLength = [int]::MaxValue
$json.RecursionLimit = 200
$utf8 = New-Object System.Text.UTF8Encoding($false)

Add-Type -Namespace Dmx -Name Assoc -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("shlwapi.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode)]
public static extern uint AssocQueryString(uint flags, uint str, string assoc, string extra, System.Text.StringBuilder pszOut, ref uint pcchOut);
'@

$IMAGE_EXTS = @('.png', '.jpg', '.jpeg', '.gif', '.bmp', '.tif', '.tiff', '.webp', '.emf', '.wmf')
$MAX_IMAGE_BYTES = 12 * 1024 * 1024
$OPENABLE =@('.pdf', '.docx', '.doc', '.pptx', '.ppt', '.md', '.txt', '.xlsx', '.xlsm', '.xls', '.one',
              '.png', '.jpg', '.jpeg', '.gif', '.bmp', '.tif', '.tiff', '.webp')

$CONNECT_MS = 10000          # waiting for the pipe (not there yet, or every instance taken)
$DRAIN_MS = 30000            # once stdin has ended: how long the answers still awaited may take
$WHOAMI_MS = 60000
$UNREACHABLE = 'The dmx server (' + $Server + ') cannot be reached. Check the network or ask IT.'
$BUSY = 'The dmx server is busy (too many connections). Try again in a minute.'
$REFUSED = 'Your Windows account is not accepted by the dmx server.'

function Write-Diag([string]$msg) {
    [Console]::Error.WriteLine('dmx-relay: ' + $msg)
}

if ($PipePrefix -notmatch '^[A-Za-z0-9_.-]*$') { Write-Diag 'invalid -PipePrefix'; exit 2 }
if (-not $WhoAmI -and $World -notmatch '^[A-Za-z0-9_.-]+$') { Write-Diag 'missing or invalid -World'; exit 2 }

# Opens \\$Server\pipe\<name>: @{ Pipe = <connected NamedPipeClientStream> } or @{ Error = <text for the user> }.
function Open-Pipe([string]$name) {
    $pipe = New-Object System.IO.Pipes.NamedPipeClientStream($Server, $name, [System.IO.Pipes.PipeDirection]::InOut,
        [System.IO.Pipes.PipeOptions]::Asynchronous, [System.Security.Principal.TokenImpersonationLevel]::Identification)
    try {
        $pipe.Connect($CONNECT_MS)
        return @{ Pipe = $pipe; Error = $null }
    } catch {
        $e = $_.Exception
        if ($e -is [System.Management.Automation.MethodInvocationException] -and $e.InnerException) { $e = $e.InnerException }
        $pipe.Dispose()
        Write-Diag ('could not open the pipe ' + $name + ' on ' + $Server + ': ' + $e.GetType().Name)
        if ($e -is [System.UnauthorizedAccessException]) { return @{ Pipe = $null; Error = $REFUSED } }
        # every instance taken: ERROR_SEM_TIMEOUT (121) at the end of the wait, or ERROR_PIPE_BUSY (231)
        $code = $e.HResult -band 0xFFFF
        if ($e -is [System.IO.IOException] -and ($code -eq 121 -or $code -eq 231)) { return @{ Pipe = $null; Error = $BUSY } }
        return @{ Pipe = $null; Error = $UNREACHABLE }   # no such pipe (TimeoutException), network path not found...
    }
}

function Send-PipeLine($pipe, [string]$line) {
    $bytes = $utf8.GetBytes($line + "`n")
    $pipe.Write($bytes, 0, $bytes.Length)
}

function New-PipeReader($pipe) { return (New-Object System.IO.StreamReader($pipe, $utf8, $false, 65536)) }

$stdout = New-Object System.IO.StreamWriter([Console]::OpenStandardOutput(), $utf8)
$stdout.NewLine = "`n"
$stdout.AutoFlush = $true

function Write-Line([string]$s) { $stdout.WriteLine($s) }

if ($WhoAmI) {
    $c = Open-Pipe ($PipePrefix + 'whoami')
    if ($c.Error) { Write-Diag $c.Error; exit 1 }
    $answer = $null
    try {
        Send-PipeLine $c.Pipe '{}'   # the server identifies a connection once its first line has come
        $t = (New-PipeReader $c.Pipe).ReadLineAsync()
        if ($t.Wait($WHOAMI_MS)) { $answer = $t.Result }
    } catch {
        Write-Diag ('whoami failed: ' + $_.Exception.GetType().Name)
    } finally {
        $c.Pipe.Dispose()
    }
    if (-not $answer) { Write-Diag ('No answer from the dmx server (' + $Server + ').'); exit 1 }
    Write-Line $answer
    try { $who = $json.DeserializeObject($answer) } catch { exit 1 }
    if ($who -isnot [System.Collections.IDictionary] -or $who.ContainsKey('error')) { exit 1 }
    exit 0
}

function New-ErrorLine($id, [string]$message) {
    $o = [ordered]@{ jsonrpc = '2.0'; id = $id; error = [ordered]@{ code = -32000; message = $message } }
    return $json.Serialize($o)
}

function Save-Image($m) {
    $name = [System.IO.Path]::GetFileName([string]$m['file'])  # never a path from the server
    if (-not $name) { throw 'no file name' }
    $ext = [System.IO.Path]::GetExtension($name).ToLowerInvariant()
    if ($IMAGE_EXTS -notcontains $ext) { throw 'Only an image file can be saved.' }
    $b64 = [string]$m['data']
    if ($b64.Length -gt ([int](($MAX_IMAGE_BYTES * 4) / 3) + 16)) { throw 'This picture is too large to save.' }
    $data = [Convert]::FromBase64String($b64)
    if ($data.Length -gt $MAX_IMAGE_BYTES) { throw 'This picture is too large to save.' }
    $base = [System.IO.Path]::GetFileNameWithoutExtension($name)
    [void][System.IO.Directory]::CreateDirectory($ExportDir)
    $target = [System.IO.Path]::Combine($ExportDir, $base + $ext)
    $n = 2
    while ([System.IO.File]::Exists($target)) {
        $target = [System.IO.Path]::Combine($ExportDir, ($base + '_' + $n + $ext))
        $n++
    }
    [System.IO.File]::WriteAllBytes($target, $data)
    return ("Saved " + $m['what'] + " of " + $m['source'] + " to " + $target + " (" + [int][math]::Floor($data.Length / 1024) +
            " KB), in the local export folder " + $ExportDir + " on the user's PC. If you work in a sandboxed " +
            "workspace that cannot see this folder, ask the user to add it to the workspace.")
}

# One argument of a command line: quoted when it holds white space; refuses a quote (it could inject
# switches) and a trailing backslash (it would escape the closing quote).
function ConvertTo-CmdArg([string]$a) {
    if ($a.Contains('"') -or $a.EndsWith('\')) { throw 'This file cannot be opened: unsafe characters in its path.' }
    if ($a.Length -eq 0 -or $a -match '\s') { return '"' + $a + '"' }
    return $a
}

function Build-CommandLine([string[]]$parts) {
    return (($parts | ForEach-Object { ConvertTo-CmdArg $_ }) -join ' ')
}

function Start-Launch([string[]]$arguments, [string]$path, [string]$verb) {
    if ($arguments) {
        $exe = $arguments[0]
        $rest = Build-CommandLine @($arguments | Select-Object -Skip 1)
        if ($OpenWith) {
            # the test launcher receives the exact command line that would be started
            & $OpenWith ((ConvertTo-CmdArg $exe) + ' ' + $rest) | Out-Null
            return
        }
        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $exe
        $psi.Arguments = $rest
        $psi.UseShellExecute = $false
        [void][System.Diagnostics.Process]::Start($psi)
        return
    }
    if ($OpenWith) {
        $a = @($path)
        if ($verb -ne 'open') { $a += $verb }
        & $OpenWith @a | Out-Null
    } elseif ($verb -eq 'open') {
        Start-Process -FilePath $path | Out-Null
    } else {
        Start-Process -FilePath $path -Verb $verb | Out-Null
    }
}

# The program the user's file association (UserChoice included) names for an extension, like the local
# tool (AssocQueryString ASSOCSTR_EXECUTABLE).
function Get-DefaultApp([string]$ext) {
    $sb = New-Object System.Text.StringBuilder 1024
    $len = [uint32]1024
    if ([Dmx.Assoc]::AssocQueryString(0, 2, $ext, $null, $sb, [ref]$len) -ne 0) { return '' }
    return $sb.ToString()
}

# Throws unless the path is an existing file on a drive letter or on an allowed UNC host: never a URL,
# a protocol handler, a relative path, a stream or a path with a quote.
function Assert-OpenablePath([string]$path) {
    $refuse = 'This file cannot be opened'
    if ($path.Contains('"') -or $path.Contains('/')) { throw ($refuse + ': unsafe characters in its path.') }
    if ($path -match '^[A-Za-z]:\\') {
        if ($path.IndexOf(':', 2) -ge 0) { throw ($refuse + ': unsafe characters in its path.') }
    } elseif ($path -match '^\\\\([^\\/:]+)\\') {
        if ($path.IndexOf(':') -ge 0) { throw ($refuse + ': unsafe characters in its path.') }
        # Fail closed: only a plain DNS-style host name that is exactly in the list; an empty list (or the
        # manifest placeholder that was never substituted) refuses every network path. No lookup is made
        # before this check passes.
        $hostName = $Matches[1].TrimEnd('.')
        $list = $AllowedHosts
        if ($list -like '*${user_config.*') { $list = '' }
        $allowed = @($list -split '[,;\s]+' | ForEach-Object { $_.TrimEnd('.') } | Where-Object { $_ })
        if ($hostName -notmatch '^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*$' -or
            -not ($allowed | Where-Object { $_ -ieq $hostName })) {
            throw ($refuse + ': the server host is not allowed.')
        }
    } else {
        throw ($refuse + ': it is not a drive or network path.')
    }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { throw ($refuse + ': it was not found on this PC.') }
}

function Open-Local($m) {
    $path = [string]$m['path']
    Assert-OpenablePath $path
    $ext = [System.IO.Path]::GetExtension($path).ToLowerInvariant()
    if ($OPENABLE -notcontains $ext) { throw 'This type of file cannot be opened.' }
    $page = $null
    if ($null -ne $m['page']) { $page = [int]$m['page'] }
    if ($ext -eq '.pdf' -and $page -and $page -gt 1) {
        $app = Get-DefaultApp '.pdf'
        $leaf = [System.IO.Path]::GetFileName($app).ToLowerInvariant()
        if ($OpenWith -or @('acrobat.exe', 'acrord32.exe', 'acrord64.exe') -contains $leaf) {
            $exe = $app; if ($OpenWith) { $exe = 'acrobat.exe' }
            Start-Launch @($exe, '/A', ('page=' + $page), $path) '' 'open'
            return "at page $page"
        }
        if (@('msedge.exe', 'chrome.exe', 'firefox.exe') -contains $leaf) {
            $u = (New-Object System.Uri($path)).AbsoluteUri + '#page=' + $page
            Start-Launch @($app, $u) '' 'open'
            return "at page $page"
        }
        Start-Launch $null $path 'open'
        return "(the default PDF viewer cannot jump to a page: go to page $page)"
    }
    if ($ext -eq '.docx' -or $ext -eq '.doc') {
        try {
            Start-Launch $null $path 'OpenAsReadOnly'
            if ($page) { return "read-only (Word cannot jump to a page: go to page ~$page)" }
            return 'read-only'
        } catch { }
    }
    Start-Launch $null $path 'open'
    if (-not $page -or $page -eq 1) { return '' }
    return "(go to page $page)"
}

# Carries out the marker of a tool answer that is the answer to a forwarded export_image / open_document
# request ($expected: 'save' / 'open'). Returns $true when the message was rewritten; $false (message left
# as it is, plain text for Claude) when it is not such a marker, is the other action, or is an error result.
function Convert-Marker($msg, [string]$expected) {
    $res = $msg['result']
    if ($null -eq $res -or $res -isnot [System.Collections.IDictionary]) { return $false }
    if ($res['isError'] -eq $true) { return $false }
    $content = $res['content']
    if ($null -eq $content -or $content.Count -lt 1) { return $false }
    $first = $content[0]
    if ($first -isnot [System.Collections.IDictionary]) { return $false }
    $text = $first['text']
    if ($text -isnot [string] -or -not $text.StartsWith('DMX-RELAY ')) { return $false }
    try {
        $m = $json.DeserializeObject($text.Substring(10))
        if ($m['action'] -ne $expected) { return $false }
        if ($expected -eq 'save') { $new = Save-Image $m }
        else {
            $how = Open-Local $m
            $new = ('Opened ' + $m['path'] + ' ' + $how + '.')
        }
    } catch {
        Write-Diag ('could not carry out a relay action: ' + $_.Exception.GetType().Name)
        $new = 'The action could not be carried out on this PC: ' + $_.Exception.Message
        $res['isError'] = $true
    }
    $first['text'] = $new
    return $true
}

function Get-IdKey($id) { return ($id.GetType().Name + ':' + $id) }

# Requests forwarded and not answered yet: id key -> id (each gets an error if the pipe breaks).
$waiting = @{}
# Of those, the export_image / open_document requests: id key -> expected action ('save' / 'open').
$pending = @{}
$pipe = $null
$fromPipe = $null
$pipeTask = $null
$connectError = $null   # the pipe could not be opened: the first request with an id gets it, then the relay ends

function Stop-Broken {
    Write-Diag 'the connection to the dmx server ended'
    foreach ($id in @($waiting.Values)) { Write-Line (New-ErrorLine $id $UNREACHABLE) }
    exit 1
}

# A line from Claude: opens the pipe on the first one, notes the requests, sends the line unchanged.
function Send-ClientLine([string]$line) {
    if (-not $line.Trim()) { return }
    $id = $null
    $hasId = $false
    $key = $null
    $req = $null
    try {
        $req = $json.DeserializeObject($line)
    } catch {
        Write-Line (New-ErrorLine $null 'The relay received a message that is not valid JSON.')
        return
    }
    if ($req -is [System.Collections.IDictionary] -and $req.ContainsKey('id') -and $null -ne $req['id']) {
        $hasId = $true; $id = $req['id']; $key = Get-IdKey $id
    }
    if (-not $script:connectError -and $null -eq $script:pipe) {
        $c = Open-Pipe ($PipePrefix + $World)
        if ($c.Error) {
            $script:connectError = $c.Error
        } else {
            $script:pipe = $c.Pipe
            $script:fromPipe = New-PipeReader $c.Pipe
            $script:pipeTask = $script:fromPipe.ReadLineAsync()
        }
    }
    if ($script:connectError) {
        if ($hasId) { Write-Line (New-ErrorLine $id $script:connectError); exit 1 }
        return
    }
    if ($hasId -and $req.ContainsKey('method')) {   # a request (not our answer to a server request)
        $waiting[$key] = $id
        $p = $req['params']
        if ($req['method'] -eq 'tools/call' -and $p -is [System.Collections.IDictionary]) {
            if ($p['name'] -eq 'export_image') { $pending[$key] = 'save' }
            elseif ($p['name'] -eq 'open_document') { $pending[$key] = 'open' }
        }
    } elseif ($req -is [System.Collections.IDictionary] -and $req['method'] -eq 'notifications/cancelled' -and
              $req['params'] -is [System.Collections.IDictionary] -and $null -ne $req['params']['requestId']) {
        # the server never answers a cancelled request: no longer awaited, no error for it if the pipe breaks
        $cancelled = Get-IdKey $req['params']['requestId']
        $waiting.Remove($cancelled)
        $pending.Remove($cancelled)
    }
    try {
        Send-PipeLine $script:pipe $line
    } catch {
        Write-Diag ('could not write to the dmx server: ' + $_.Exception.GetType().Name)
        Stop-Broken
    }
}

# A line from the server: answers may come in any order and messages without a request (notifications,
# server requests) at any time; all go to Claude unchanged, except the answer to a pending export_image /
# open_document request (its own id), whose marker is carried out here.
function Receive-ServerLine([string]$line) {
    if (-not $line.Trim()) { return }
    $msg = $null
    try { $msg = $json.DeserializeObject($line) } catch { Write-Diag 'the server sent a line that is not JSON' }
    if ($msg -is [System.Collections.IDictionary] -and -not $msg.ContainsKey('method') -and $null -ne $msg['id']) {
        $key = Get-IdKey $msg['id']
        $waiting.Remove($key)
        if ($pending.ContainsKey($key)) {
            $expected = $pending[$key]
            $pending.Remove($key)
            try {
                if (Convert-Marker $msg $expected) { $line = $json.Serialize($msg) }
            } catch {
                Write-Diag ('could not read the answer: ' + $_.Exception.GetType().Name)
            }
        }
    }
    Write-Line $line
}

function Close-Pipe { if ($null -ne $pipe) { $pipe.Dispose() } }

# One loop, two reads in flight: stdin and the pipe; whichever line comes first is handled, then that read is
# started again. Ends with stdin (once the awaited answers are in) or with the pipe.
$stdin = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8)
$stdinTask = $stdin.ReadLineAsync()
$drain = $null
while ($true) {
    $tasks = New-Object 'System.Collections.Generic.List[System.Threading.Tasks.Task]'
    if ($null -ne $stdinTask) { $tasks.Add($stdinTask) }
    if ($null -ne $pipeTask) { $tasks.Add($pipeTask) }
    $wait = -1
    if ($null -ne $drain) { $wait = [int][Math]::Max(0, $DRAIN_MS - $drain.ElapsedMilliseconds) }
    $i = [System.Threading.Tasks.Task]::WaitAny($tasks.ToArray(), $wait)
    if ($i -lt 0) {
        Write-Diag 'stdin has ended and the last answers did not come'
        Close-Pipe
        exit 1
    }
    if ([object]::ReferenceEquals($tasks[$i], $stdinTask)) {
        $line = $stdinTask.GetAwaiter().GetResult()
        if ($null -eq $line) {
            $stdinTask = $null
            if ($connectError) { exit 1 }
            if ($null -eq $pipe -or $waiting.Count -eq 0) { Close-Pipe; exit 0 }
            $drain = [System.Diagnostics.Stopwatch]::StartNew()
            continue
        }
        $stdinTask = $stdin.ReadLineAsync()
        Send-ClientLine $line
    } else {
        $line = $null
        try {
            $line = $pipeTask.GetAwaiter().GetResult()
        } catch {
            Write-Diag ('could not read from the dmx server: ' + $_.Exception.GetType().Name)
        }
        if ($null -eq $line) { Stop-Broken }
        $pipeTask = $fromPipe.ReadLineAsync()
        Receive-ServerLine $line
        if ($null -eq $stdinTask -and $waiting.Count -eq 0) { Close-Pipe; exit 0 }
    }
}
