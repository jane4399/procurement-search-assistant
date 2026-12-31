namespace Procurement.MailIngestion;

public sealed record DiscoveryResult(int Queued, int Rejected, int Deferred, bool ScanComplete = true);

/// <summary>
/// Reads immutable snapshots from a staging folder without moving, renaming,
/// touching, deleting or changing any source file. The queue is the checkpoint.
/// </summary>
public sealed class BatchDiscovery : IDisposable
{
    public const int MaxFilesPerScan = 100;
    private static readonly TimeSpan MinimumFileAge = TimeSpan.FromSeconds(5);
    private readonly string inbox;
    private readonly JobQueue queue;
    private readonly SemaphoreSlim scanLock = new(1, 1);
    private IEnumerator<string>? files;

    public BatchDiscovery(string inbox, JobQueue queue)
    {
        if (!Path.IsPathFullyQualified(inbox)) throw new ArgumentException("ABSOLUTE_INBOX_REQUIRED");
        this.inbox = Path.GetFullPath(inbox);
        this.queue = queue;
    }

    public async Task<DiscoveryResult> ScanAsync(DateTimeOffset now, CancellationToken cancellationToken)
    {
        await scanLock.WaitAsync(cancellationToken);
        try
        {
            AssertNoLinks(inbox);
            if (!Directory.Exists(inbox)) throw new DirectoryNotFoundException("INBOX_UNAVAILABLE");
            var queued = 0;
            var rejected = 0;
            var deferred = 0;
            // Keep a bounded enumeration cursor across scans. Poison files at the
            // beginning cannot starve later files. A new pass sees new filenames.
            files ??= Directory.EnumerateFiles(inbox, "*", SearchOption.TopDirectoryOnly).GetEnumerator();
            for (var index = 0; index < MaxFilesPerScan; index++)
            {
                cancellationToken.ThrowIfCancellationRequested();
                if (!files.MoveNext())
                {
                    files.Dispose();
                    files = null;
                    break;
                }
                var path = files.Current;
                // In-progress producers must use a non-.json suffix and only publish
                // the final filename once complete. Nested directories are never read.
                if (!string.Equals(Path.GetExtension(path), ".json", StringComparison.OrdinalIgnoreCase)) continue;
                try
                {
                    AssertNoLinks(inbox);
                    AssertNoLinks(path);
                    var before = new FileInfo(path);
                    before.Refresh();
                    if (!before.Exists) { deferred++; continue; }
                    if ((before.Attributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != 0)
                    { rejected++; continue; }
                    if (before.Length > BatchValidator.MaxInputBytes || before.Length == 0)
                    { rejected++; continue; }
                    if (now.UtcDateTime - before.LastWriteTimeUtc < MinimumFileAge)
                    { deferred++; continue; }
                    var size = before.Length;
                    var modified = before.LastWriteTimeUtc;
                    var created = before.CreationTimeUtc;
                    byte[] payload;
                    await using (var stream = new FileStream(path, new FileStreamOptions
                    {
                        Mode = FileMode.Open, Access = FileAccess.Read, Share = FileShare.Read,
                        Options = FileOptions.Asynchronous | FileOptions.SequentialScan
                    }))
                    {
                        if (stream.Length != size) { deferred++; continue; }
                        payload = new byte[checked((int)size)];
                        await stream.ReadExactlyAsync(payload, cancellationToken);
                        // Detect growth beyond the snapshot, never read unboundedly.
                        var extra = new byte[1];
                        if (await stream.ReadAsync(extra, cancellationToken) != 0) { deferred++; continue; }
                    }
                    AssertNoLinks(inbox);
                    AssertNoLinks(path);
                    var after = new FileInfo(path);
                    after.Refresh();
                    if (!after.Exists || after.Length != size || after.LastWriteTimeUtc != modified || after.CreationTimeUtc != created)
                    { deferred++; continue; }
                    BatchValidator.Validate(payload);
                    if (queue.Enqueue(payload, now)) queued++;
                }
                catch (BatchValidationException) { rejected++; }
                catch (SourceLinkException) { rejected++; }
                catch (QueueCapacityException) { deferred++; }
                catch (IOException) { deferred++; }
                catch (UnauthorizedAccessException) { deferred++; }
            }
            // A bounded pass is not a claim that the entire directory was inspected.
            return new DiscoveryResult(queued, rejected, deferred, files is null);
        }
        catch
        {
            // A disappeared/replaced directory should not strand a stale enumeration.
            files?.Dispose();
            files = null;
            throw;
        }
        finally { scanLock.Release(); }
    }

    private static void AssertNoLinks(string path)
    {
        var full = Path.GetFullPath(path);
        for (var current = full; !string.IsNullOrEmpty(current); current = Path.GetDirectoryName(current))
        {
            FileSystemInfo info = Directory.Exists(current) ? new DirectoryInfo(current) : new FileInfo(current);
            if (info.LinkTarget is not null || (info.Exists && (info.Attributes & FileAttributes.ReparsePoint) != 0))
                throw new SourceLinkException();
        }
    }

    public void Dispose()
    {
        files?.Dispose();
        scanLock.Dispose();
    }

    private sealed class SourceLinkException() : IOException("SOURCE_LINK_NOT_ALLOWED");
}
