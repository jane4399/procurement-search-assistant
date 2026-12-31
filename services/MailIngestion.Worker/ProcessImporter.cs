using System.Diagnostics;
using System.Text;
using System.Text.Json;

namespace Procurement.MailIngestion;

public sealed record ImportResult(bool Succeeded, bool Retryable, string Code);

public sealed class ProcessImporter(WorkerOptions options)
{
    public Task<ImportResult> CheckAsync(CancellationToken cancellationToken) => RunAsync(null, cancellationToken);
    public Task<ImportResult> ImportAsync(byte[] payload, CancellationToken cancellationToken) => RunAsync(payload, cancellationToken);

    private async Task<ImportResult> RunAsync(byte[]? payload, CancellationToken cancellationToken)
    {
        using var process = new Process();
        process.StartInfo = new ProcessStartInfo
        {
            FileName = options.PythonExecutable,
            WorkingDirectory = options.BackendDirectory,
            UseShellExecute = false,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            CreateNoWindow = true
        };
        // All executable/argument values are operator configuration, never email input.
        foreach (var arg in new[] { "-m", "app.email_cli", "--database", options.BusinessDatabase, payload is null ? "status" : "import" })
            process.StartInfo.ArgumentList.Add(arg);
        process.StartInfo.Environment["PYTHONPATH"] = options.BackendDirectory;
        process.StartInfo.Environment["PYTHONDONTWRITEBYTECODE"] = "1";
        process.StartInfo.Environment["PYTHONUNBUFFERED"] = "1";
        process.StartInfo.Environment.Remove("MAIL_GRAPH_ACCESS_TOKEN");
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(options.ImportTimeoutSeconds));
        using var linked = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, timeout.Token);
        Task<string>? output = null;
        Task<string>? errors = null;
        Task? execute = null;
        try
        {
            if (!process.Start()) return new(false, false, "IMPORTER_START_FAILED");
            // Drain both pipes concurrently. Stop an output flood, never retain stderr.
            output = ReadBoundedAsync(process.StandardOutput, 65536, true, linked.Token);
            errors = ReadBoundedAsync(process.StandardError, 1048576, false, linked.Token);
            async Task ExecuteAsync()
            {
                if (payload is not null)
                    await process.StandardInput.BaseStream.WriteAsync(payload, linked.Token);
                process.StandardInput.Close();
                await process.WaitForExitAsync(linked.Token);
            }
            execute = ExecuteAsync();
            var tasks = new List<Task> { output, errors, execute };
            // Task.WhenAll alone can leave a child blocked on full stderr after a reader fails.
            while (tasks.Count > 0)
            {
                var done = await Task.WhenAny(tasks);
                await done;
                tasks.Remove(done);
            }
            return ParseReply(await output, process.ExitCode, payload is null);
        }
        catch (OperationCanceledException)
        {
            await StopAsync(process);
            if (cancellationToken.IsCancellationRequested) throw;
            return new(false, true, "IMPORT_TIMEOUT");
        }
        catch (OutputLimitException)
        {
            await StopAsync(process);
            return new(false, false, "IMPORT_OUTPUT_LIMIT");
        }
        catch (Exception e) when (e is IOException or System.ComponentModel.Win32Exception or InvalidOperationException)
        {
            await StopAsync(process);
            return new(false, false, "IMPORTER_PROCESS_FAILED");
        }
        finally
        {
            await linked.CancelAsync();
            foreach (var task in new Task?[] { output, errors, execute })
                if (task is not null)
                    try { await task; } catch (Exception) { /* Already classified; never print content. */ }
        }
    }

    private static ImportResult ParseReply(string json, int exitCode, bool status)
    {
        try
        {
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            if (root.ValueKind != JsonValueKind.Object) return new(false, false, "INVALID_IMPORT_ACK");
            if (HasDuplicateKeys(root)) return new(false, false, "INVALID_IMPORT_ACK");
            if (root.TryGetProperty("ok", out var ok) && ok.ValueKind == JsonValueKind.True && exitCode == 0
                && root.TryGetProperty("result", out var result) && result.ValueKind == JsonValueKind.Object)
            {
                if (status) return new(true, false, "READY");
                if (result.TryGetProperty("status", out var state) && state.GetString() == "completed"
                    && new[] { "messages", "observations", "skipped" }.All(k =>
                        result.TryGetProperty(k, out var count) && count.TryGetInt32(out var n) && n >= 0))
                    return new(true, false, "IMPORTED");
            }
            if (exitCode != 0 && root.TryGetProperty("ok", out ok) && ok.ValueKind == JsonValueKind.False
                && root.TryGetProperty("error_code", out var error) && error.ValueKind == JsonValueKind.String)
            {
                var code = error.GetString()!;
                // Stable codes only; unknown error strings cannot leak email content into logs.
                if (KnownErrors.Contains(code)) return new(false, code == "DATABASE_BUSY", code);
            }
        }
        catch (Exception e) when (e is JsonException or InvalidOperationException or FormatException) { }
        return new(false, false, "INVALID_IMPORT_ACK");
    }

    private static readonly HashSet<string> KnownErrors = [
        "DATABASE_BUSY", "MAILBOX_NOT_ALLOWED", "MAILBOX_MISMATCH", "INVALID_SOURCE_FIELD",
        "SOURCE_TIMESTAMP_REQUIRED", "SENDER_ADDRESS_REQUIRED", "INVALID_CONTENT_TYPE",
        "INVALID_ATTACHMENT_METADATA", "ATTACHMENT_LIMIT", "BATCH_LIMIT", "INVALID_ATTACHMENT_ENCODING",
        "CURSOR_VERSION_REQUIRED", "CURSOR_CONFLICT", "EXISTING_ABSOLUTE_DATABASE_REQUIRED",
        "WRONG_DATABASE_SCHEMA", "DATABASE_MIGRATION_REQUIRED", "INVALID_BATCH_JSON",
        "INVALID_BATCH_ENVELOPE", "SYNC_FAILED"
    ];

    private static bool HasDuplicateKeys(JsonElement value)
    {
        if (value.ValueKind == JsonValueKind.Object)
        {
            var keys = new HashSet<string>(StringComparer.Ordinal);
            return value.EnumerateObject().Any(p => !keys.Add(p.Name) || HasDuplicateKeys(p.Value));
        }
        return value.ValueKind == JsonValueKind.Array && value.EnumerateArray().Any(HasDuplicateKeys);
    }

    private static async Task<string> ReadBoundedAsync(StreamReader reader, int limit, bool retain, CancellationToken token)
    {
        var buffer = new char[4096];
        var result = new StringBuilder();
        var count = 0;
        while (true)
        {
            var read = await reader.ReadAsync(buffer, token);
            if (read == 0) break;
            count += read;
            if (count > limit) throw new OutputLimitException();
            if (retain) result.Append(buffer, 0, read);
        }
        return result.ToString();
    }

    private static async Task StopAsync(Process process)
    {
        try
        {
            if (!process.HasExited) process.Kill(entireProcessTree: true);
            await process.WaitForExitAsync();
        }
        catch (InvalidOperationException) { /* Start failed or process exited concurrently. */ }
    }

    private sealed class OutputLimitException : Exception;
}
