using System.Diagnostics;
using System.Text.Json;
using Xunit;

namespace Procurement.MailIngestion.Tests;

public sealed class ProcessImporterTests
{
    private const string Success = "print(json.dumps({'ok': True, 'result': {'status': 'completed', 'messages': 1, 'observations': 1, 'skipped': 0}}))";

    [Fact]
    public async Task ImportsOnlyWithCompleteAcknowledgmentAndSuccessfulExit()
    {
        using var harness = new ImportHarness(Success);
        var result = await harness.Importer.ImportAsync(Batches.Valid(), CancellationToken.None);
        Assert.True(result.Succeeded);
        Assert.False(result.Retryable);
        Assert.Equal("IMPORTED", result.Code);
    }

    [Theory]
    [InlineData("pass")]
    [InlineData("print('{}')")]
    [InlineData("print(json.dumps({'ok': True}))")]
    [InlineData("print(json.dumps({'ok': True, 'result': {}}))")]
    [InlineData("print(json.dumps({'ok': True, 'result': {'status': 'completed', 'messages': -1, 'observations': 1, 'skipped': 0}}))")]
    [InlineData("print(json.dumps({'ok': True, 'result': {'status': 'pending', 'messages': 1, 'observations': 1, 'skipped': 0}}))")]
    [InlineData("print(json.dumps({'ok': True, 'result': {'status': 'completed', 'messages': 1, 'observations': 1, 'skipped': 0}})); sys.exit(1)")]
    [InlineData("print('{\"ok\":false,\"ok\":true,\"result\":{\"status\":\"completed\",\"messages\":1,\"observations\":1,\"skipped\":0}}')")]
    [InlineData("print('{\"ok\":true,\"result\":{\"status\":\"failed\",\"status\":\"completed\",\"messages\":1,\"observations\":1,\"skipped\":0}}')")]
    public async Task ExitCodeAloneOrIncompleteResultCannotAcknowledgeJob(string script)
    {
        using var harness = new ImportHarness(script);
        var result = await harness.Importer.ImportAsync(Batches.Valid(), CancellationToken.None);
        Assert.False(result.Succeeded);
        Assert.False(result.Retryable);
        Assert.Equal("INVALID_IMPORT_ACK", result.Code);
    }

    [Theory]
    [InlineData("DATABASE_BUSY", true)]
    [InlineData("WRONG_DATABASE_SCHEMA", false)]
    [InlineData("INVALID_BATCH_JSON", false)]
    [InlineData("SYNC_FAILED", false)]
    public async Task RetriesKnownContentionButNotConfigurationAndProgrammingErrors(string code, bool retryable)
    {
        using var harness = new ImportHarness($"print(json.dumps({{'ok': False, 'error_code': '{code}'}})); sys.exit(1)");
        var result = await harness.Importer.ImportAsync(Batches.Valid(), CancellationToken.None);
        Assert.False(result.Succeeded);
        Assert.Equal(retryable, result.Retryable);
        Assert.Equal(code, result.Code);
    }

    [Fact]
    public async Task UnknownErrorsAndStderrCannotLeakMailOrCredentialsIntoResult()
    {
        const string secret = "Secret vendor quote token=do-not-log";
        using var harness = new ImportHarness($"sys.stderr.write('{secret}'); print(json.dumps({{'ok': False, 'error_code': '{secret}'}})); sys.exit(1)");
        var result = await harness.Importer.ImportAsync(Batches.Valid(), CancellationToken.None);
        Assert.Equal("INVALID_IMPORT_ACK", result.Code);
        Assert.DoesNotContain(secret, result.ToString(), StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("stdout", 70000)]
    [InlineData("stderr", 1100000)]
    public async Task OutputFloodIsBoundedAndDoesNotHangWorker(string stream, int count)
    {
        using var harness = new ImportHarness($"sys.{stream}.write('x' * {count}); sys.{stream}.flush(); time.sleep(30)");
        var stopwatch = Stopwatch.StartNew();
        var result = await harness.Importer.ImportAsync(Batches.Valid(), CancellationToken.None);
        Assert.Equal("IMPORT_OUTPUT_LIMIT", result.Code);
        Assert.False(result.Retryable);
        Assert.True(stopwatch.Elapsed < TimeSpan.FromSeconds(10));
    }

    [Fact]
    public async Task TimeoutKillsAndReapsImporterBeforeReturningRetry()
    {
        using var harness = new ImportHarness("time.sleep(30)", timeoutSeconds: 1, capturePid: true);
        var result = await harness.Importer.ImportAsync(Batches.Valid(), CancellationToken.None);
        Assert.Equal("IMPORT_TIMEOUT", result.Code);
        Assert.True(result.Retryable);
        AssertExited(harness.ReadPid());
    }

    [Fact]
    public async Task CallerCancellationKillsChildAndDoesNotAcknowledgeJob()
    {
        using var harness = new ImportHarness("time.sleep(30)", capturePid: true);
        using var cancellation = new CancellationTokenSource();
        var task = harness.Importer.ImportAsync(Batches.Valid(), cancellation.Token);
        await harness.WaitForPidAsync();
        cancellation.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => task);
        AssertExited(harness.ReadPid());
    }

    [Fact]
    public async Task PayloadIsSentOnStdinAndCannotBecomeShellArguments()
    {
        using var harness = new ImportHarness(Success, captureInput: true);
        var payload = Batches.Raw("$(touch SHOULD_NOT_EXIST); <script>email input is data</script>");
        var result = await harness.Importer.ImportAsync(payload, CancellationToken.None);

        Assert.True(result.Succeeded);
        using var capture = JsonDocument.Parse(File.ReadAllText(harness.CapturePath));
        Assert.Equal(System.Text.Encoding.UTF8.GetString(payload), capture.RootElement.GetProperty("payload").GetString());
        var args = capture.RootElement.GetProperty("argv").EnumerateArray().Select(value => value.GetString()).ToArray();
        Assert.Equal(new[] { "--database", harness.Options.BusinessDatabase, "import" }, args.Skip(1));
        Assert.False(File.Exists(Path.Combine(harness.Options.BackendDirectory, "SHOULD_NOT_EXIST")));
    }

    [Fact]
    public async Task PreflightUsesReadOnlyStatusCommandAndNoBatch()
    {
        using var harness = new ImportHarness("print(json.dumps({'ok': True, 'result': {'counts': {}}}))", captureInput: true);
        var result = await harness.Importer.CheckAsync(CancellationToken.None);
        Assert.True(result.Succeeded);
        using var capture = JsonDocument.Parse(File.ReadAllText(harness.CapturePath));
        Assert.Equal("", capture.RootElement.GetProperty("payload").GetString());
        Assert.Equal("status", capture.RootElement.GetProperty("argv").EnumerateArray().Last().GetString());
    }

    private static void AssertExited(int pid)
    {
        try
        {
            using var process = Process.GetProcessById(pid);
            Assert.True(process.HasExited, "The importer child must be reaped before the lease can be retried.");
        }
        catch (ArgumentException) { /* Reaped child is no longer in process table. */ }
    }

    private sealed class ImportHarness : IDisposable
    {
        private readonly TestFiles files = new();
        public WorkerOptions Options { get; }
        public ProcessImporter Importer { get; }
        public string CapturePath => Path.Combine(files.Root, "captured-input.json");
        private string PidPath => Path.Combine(files.Root, "child.pid");

        public ImportHarness(string script, int timeoutSeconds = 15, bool capturePid = false, bool captureInput = false)
        {
            var backend = Path.Combine(files.Root, "fake backend");
            Directory.CreateDirectory(Path.Combine(backend, "app"));
            File.WriteAllText(Path.Combine(backend, "app", "__init__.py"), "");
            var prefix = "import json, sys, os, time\npayload = sys.stdin.buffer.read().decode('utf-8')\n";
            if (capturePid)
                prefix += $"with open({JsonSerializer.Serialize(PidPath)}, 'w') as f: f.write(str(os.getpid()))\n";
            if (captureInput)
                prefix += $"with open({JsonSerializer.Serialize(CapturePath)}, 'w') as f: json.dump({{'argv': sys.argv, 'payload': payload}}, f)\n";
            File.WriteAllText(Path.Combine(backend, "app", "email_cli.py"), prefix + script + "\n");
            Options = new WorkerOptions
            {
                InboxDirectory = files.Inbox,
                StateDirectory = Path.Combine(files.Root, "state"),
                PythonExecutable = FindPython(),
                BackendDirectory = backend,
                BusinessDatabase = Path.Combine(files.Root, "database with spaces;still-data.sqlite"),
                ImportTimeoutSeconds = timeoutSeconds,
            };
            Importer = new ProcessImporter(Options);
        }

        public int ReadPid() => int.Parse(File.ReadAllText(PidPath));

        public async Task WaitForPidAsync()
        {
            for (var i = 0; i < 200 && !File.Exists(PidPath); i++) await Task.Delay(25);
            Assert.True(File.Exists(PidPath), "Synthetic Python child did not start within 5 seconds.");
        }

        public void Dispose() => files.Dispose();

        private static string FindPython()
        {
            var configured = Environment.GetEnvironmentVariable("MAIL_WORKER_TEST_PYTHON");
            if (!string.IsNullOrWhiteSpace(configured)) return configured;
            for (var directory = new DirectoryInfo(AppContext.BaseDirectory); directory is not null; directory = directory.Parent)
            {
                var candidate = Path.Combine(directory.FullName, "backend", ".venv", "bin", "python");
                if (File.Exists(candidate)) return candidate;
            }
            throw new InvalidOperationException("Set MAIL_WORKER_TEST_PYTHON to an existing Python interpreter for subprocess tests.");
        }
    }
}
