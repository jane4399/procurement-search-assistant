using Xunit;

namespace Procurement.MailIngestion.Tests;

public sealed class BatchDiscoveryTests
{
    [Fact]
    public async Task DiscoveryAndRescanNeverModifySourceFileOrCreateAcknowledgmentThere()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        var bytes = Batches.Valid();
        var path = files.WriteBatch("stock.json", bytes, now.AddMinutes(-1));
        var modified = File.GetLastWriteTimeUtc(path);
        var queue = Open(files);
        var discovery = new BatchDiscovery(files.Inbox, queue);

        var first = await discovery.ScanAsync(now, CancellationToken.None);
        var second = await discovery.ScanAsync(now.AddSeconds(10), CancellationToken.None);

        Assert.Equal(1, first.Queued);
        Assert.Equal(0, second.Queued);
        Assert.Equal(bytes, File.ReadAllBytes(path));
        Assert.Equal(modified, File.GetLastWriteTimeUtc(path));
        Assert.Equal(new[] { path }, Directory.GetFileSystemEntries(files.Inbox));
    }

    [Fact]
    public async Task RecentlyWrittenFilesAreDeferredUntilSettled()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        files.WriteBatch("still-arriving.json", Batches.Valid(), now);
        var queue = Open(files);
        var discovery = new BatchDiscovery(files.Inbox, queue);

        var fresh = await discovery.ScanAsync(now, CancellationToken.None);
        var settled = await discovery.ScanAsync(now.AddSeconds(6), CancellationToken.None);

        Assert.Equal(0, fresh.Queued);
        Assert.Equal(1, fresh.Deferred);
        Assert.Equal(1, settled.Queued);
    }

    [Fact]
    public async Task PartialJsonStaysInSourceAndCanBeAcceptedOnceProducerFinishesIt()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        var partial = Batches.Raw("{\"mailbox\":");
        var path = files.WriteBatch("partial.json", partial, now.AddMinutes(-1));
        var queue = Open(files);
        var discovery = new BatchDiscovery(files.Inbox, queue);

        var incomplete = await discovery.ScanAsync(now, CancellationToken.None);
        Assert.Equal(0, incomplete.Queued);
        Assert.Equal(1, incomplete.Rejected);
        Assert.Equal(partial, File.ReadAllBytes(path));

        files.WriteBatch("partial.json", Batches.Valid(), now.AddMinutes(-1));
        var complete = await discovery.ScanAsync(now, CancellationToken.None);
        Assert.Equal(1, complete.Queued);
    }

    [Fact]
    public async Task SnapshotDoesNotChangeWhenSourceIsOverwrittenAfterEnqueue()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        var original = Batches.Valid("original");
        files.WriteBatch("stock.json", original, now.AddMinutes(-1));
        var queue = Open(files);
        await new BatchDiscovery(files.Inbox, queue).ScanAsync(now, CancellationToken.None);
        files.WriteBatch("stock.json", Batches.Valid("replacement"), now.AddMinutes(-1));

        Assert.Equal(original, Assert.IsType<Job>(queue.Claim(now, TimeSpan.FromMinutes(2))).Payload);
    }

    [Fact]
    public async Task SymlinkFileIsNotFollowed()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        var outside = Path.Combine(files.Root, "outside.json");
        File.WriteAllBytes(outside, Batches.Valid());
        File.SetLastWriteTimeUtc(outside, now.AddMinutes(-1).UtcDateTime);
        var link = Path.Combine(files.Inbox, "link.json");
        File.CreateSymbolicLink(link, outside);
        var queue = Open(files);

        var result = await new BatchDiscovery(files.Inbox, queue).ScanAsync(now, CancellationToken.None);

        Assert.Equal(0, result.Queued);
        Assert.Equal(1, result.Rejected);
        Assert.Equal(Batches.Valid(), File.ReadAllBytes(outside));
        Assert.NotNull(new FileInfo(link).LinkTarget);
    }

    [Fact]
    public async Task OversizeSourceIsRejectedBeforeImportAndRetainedUnchanged()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        var path = Path.Combine(files.Inbox, "oversize.json");
        const long length = 48L * 1024 * 1024 + 1;
        using (var file = File.Create(path)) file.SetLength(length);
        File.SetLastWriteTimeUtc(path, now.AddMinutes(-1).UtcDateTime);
        var queue = Open(files);

        var result = await new BatchDiscovery(files.Inbox, queue).ScanAsync(now, CancellationToken.None);

        Assert.Equal(0, result.Queued);
        Assert.Equal(1, result.Rejected);
        Assert.Equal(length, new FileInfo(path).Length);
        Assert.Null(queue.Claim(now, TimeSpan.FromMinutes(1)));
    }

    [Fact]
    public async Task QueueCapacityDefersFileWithoutMovingOrLosingIt()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        var queue = new JobQueue(new QueueOptions(files.QueuePath, MaxPendingJobs: 1));
        queue.Initialize();
        queue.Enqueue(Batches.Valid("prior"), now);
        var bytes = Batches.Valid("new");
        var path = files.WriteBatch("new.json", bytes, now.AddMinutes(-1));

        var result = await new BatchDiscovery(files.Inbox, queue).ScanAsync(now, CancellationToken.None);

        Assert.Equal(0, result.Queued);
        Assert.Equal(1, result.Deferred);
        Assert.Equal(bytes, File.ReadAllBytes(path));
    }

    [Fact]
    public async Task CancelledScanDoesNotEnqueue()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        files.WriteBatch("stock.json", Batches.Valid(), now.AddMinutes(-1));
        var queue = Open(files);
        using var cts = new CancellationTokenSource();
        cts.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            new BatchDiscovery(files.Inbox, queue).ScanAsync(now, cts.Token));
        Assert.Null(queue.Claim(now, TimeSpan.FromMinutes(1)));
    }

    [Fact]
    public async Task BoundedScanResumesBeyondPoisonFilesInsteadOfRestartingAtBeginning()
    {
        using var files = new TestFiles();
        var now = DateTimeOffset.UtcNow;
        for (var index = 0; index < 101; index++)
            files.WriteBatch($"poison-{index:000}.json", Batches.Raw("not-json"), now.AddMinutes(-1));
        var last = Directory.EnumerateFiles(files.Inbox).Last();
        File.WriteAllBytes(last, Batches.Valid());
        File.SetLastWriteTimeUtc(last, now.AddMinutes(-1).UtcDateTime);
        var queue = Open(files);
        using var discovery = new BatchDiscovery(files.Inbox, queue);

        var first = await discovery.ScanAsync(now, CancellationToken.None);
        var second = await discovery.ScanAsync(now, CancellationToken.None);

        Assert.Equal(100, first.Rejected);
        Assert.Equal(0, first.Queued);
        Assert.False(first.ScanComplete);
        Assert.Equal(1, second.Queued);
        Assert.Equal(0, second.Rejected);
        Assert.True(second.ScanComplete);
        Assert.Equal(101, Directory.GetFiles(files.Inbox).Length);
    }

    private static JobQueue Open(TestFiles files)
    {
        var queue = new JobQueue(new QueueOptions(files.QueuePath));
        queue.Initialize();
        return queue;
    }
}
