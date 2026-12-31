using Xunit;

namespace Procurement.MailIngestion.Tests;

public sealed class JobQueueTests
{
    private static readonly DateTimeOffset Now = new(2026, 10, 5, 12, 0, 0, TimeSpan.Zero);
    private static readonly TimeSpan Lease = TimeSpan.FromSeconds(10);

    [Fact]
    public async Task SimultaneousDiscoveryStoresOnlyOneSnapshot()
    {
        using var files = new TestFiles();
        var options = new QueueOptions(files.QueuePath);
        new JobQueue(options).Initialize();
        var attempts = await Task.WhenAll(Enumerable.Range(0, 12).Select(_ => Task.Run(() =>
            new JobQueue(options).Enqueue(Batches.Valid(), Now))));

        Assert.Single(attempts, added => added);
        Assert.Equal(1, new JobQueue(options).Stats()["pending"]);
    }

    [Fact]
    public async Task AtomicClaimLetsOnlyOneWorkerOwnTheSameJob()
    {
        using var files = new TestFiles();
        var options = new QueueOptions(files.QueuePath);
        var queue = new JobQueue(options);
        queue.Initialize();
        queue.Enqueue(Batches.Valid(), Now);

        var claims = await Task.WhenAll(Enumerable.Range(0, 12).Select(_ => Task.Run(() =>
            new JobQueue(options).Claim(Now, Lease))));

        var job = Assert.Single(claims, job => job is not null);
        Assert.Equal(1, job!.Attempt);
        Assert.Equal(1, queue.Stats()["running"]);
    }

    [Fact]
    public void ExpiredLeaseCannotCompleteOrRetryAReclaimedJob()
    {
        using var files = new TestFiles();
        var queue = Open(files);
        queue.Enqueue(Batches.Valid(), Now);
        var stale = Assert.IsType<Job>(queue.Claim(Now, Lease));
        var current = Assert.IsType<Job>(queue.Claim(Now + Lease + TimeSpan.FromSeconds(1), Lease));

        Assert.Equal(stale.Id, current.Id);
        Assert.NotEqual(stale.LeaseToken, current.LeaseToken);
        Assert.Equal(2, current.Attempt);
        Assert.False(queue.Complete(stale, Now + Lease + TimeSpan.FromSeconds(2)));
        Assert.False(queue.Fail(stale, "DATABASE_BUSY", true, Now + Lease + TimeSpan.FromSeconds(2), 5, TimeSpan.Zero));
        Assert.True(queue.Complete(current, Now + Lease + TimeSpan.FromSeconds(2)));
        Assert.Equal(1, queue.Stats()["succeeded"]);
        Assert.Null(queue.Claim(Now + TimeSpan.FromDays(1), Lease));
    }

    [Fact]
    public void ExpiredLeaseCannotWriteEvenBeforeAnotherWorkerReclaimsIt()
    {
        using var files = new TestFiles();
        var queue = Open(files);
        queue.Enqueue(Batches.Valid(), Now);
        var stale = Assert.IsType<Job>(queue.Claim(Now, Lease));

        Assert.False(queue.Complete(stale, Now + Lease));
        Assert.False(queue.Fail(stale, "DATABASE_BUSY", true, Now + Lease, 5, TimeSpan.Zero));
        Assert.Equal(1, queue.Stats()["running"]);
    }

    [Fact]
    public void RetryWaitsUntilDueAndPermanentFailureStopsImmediately()
    {
        using var files = new TestFiles();
        var queue = Open(files);
        queue.Enqueue(Batches.Valid(), Now);
        var first = Assert.IsType<Job>(queue.Claim(Now, Lease));

        Assert.True(queue.Fail(first, "DATABASE_BUSY", true, Now, 5, TimeSpan.FromSeconds(30)));
        Assert.Null(queue.Claim(Now + TimeSpan.FromSeconds(29), Lease));
        var retry = Assert.IsType<Job>(queue.Claim(Now + TimeSpan.FromSeconds(30), Lease));
        Assert.Equal(2, retry.Attempt);
        Assert.True(queue.Fail(retry, "WRONG_DATABASE_SCHEMA", false, Now + TimeSpan.FromSeconds(31), 5, TimeSpan.Zero));
        Assert.Equal(1, queue.Stats()["failed"]);
        Assert.Null(queue.Claim(Now + TimeSpan.FromDays(1), Lease));
    }

    [Fact]
    public void RetryableFailuresStopAtAttemptCap()
    {
        using var files = new TestFiles();
        var queue = Open(files, maxAttempts: 2);
        queue.Enqueue(Batches.Valid(), Now);
        var first = Assert.IsType<Job>(queue.Claim(Now, Lease));
        queue.Fail(first, "DATABASE_BUSY", true, Now, 2, TimeSpan.Zero);
        var second = Assert.IsType<Job>(queue.Claim(Now, Lease));
        queue.Fail(second, "DATABASE_BUSY", true, Now, 2, TimeSpan.Zero);

        Assert.Null(queue.Claim(Now + TimeSpan.FromDays(1), Lease));
        Assert.Equal(1, queue.Stats()["failed"]);
    }

    [Fact]
    public void RepeatedCrashesAlsoExhaustAttemptCap()
    {
        using var files = new TestFiles();
        var queue = Open(files, maxAttempts: 2);
        queue.Enqueue(Batches.Valid(), Now);
        Assert.NotNull(queue.Claim(Now, Lease));
        Assert.NotNull(queue.Claim(Now + Lease + TimeSpan.FromSeconds(1), Lease));

        Assert.Null(queue.Claim(Now + Lease + Lease + TimeSpan.FromSeconds(2), Lease));
        Assert.Equal(1, queue.Stats()["failed"]);
    }

    [Fact]
    public void QueuePersistsImmutableBytesAcrossCallerChangesAndRestarts()
    {
        using var files = new TestFiles();
        var queue = Open(files);
        var payload = Batches.Valid();
        var expected = payload.ToArray();
        queue.Enqueue(payload, Now);
        Array.Fill(payload, (byte)'x');

        var restarted = new JobQueue(new QueueOptions(files.QueuePath));
        restarted.Initialize();
        var first = Assert.IsType<Job>(restarted.Claim(Now, Lease));
        Assert.Equal(expected, first.Payload);
        Array.Fill(first.Payload, (byte)'y');
        var second = Assert.IsType<Job>(restarted.Claim(Now + Lease + TimeSpan.FromSeconds(1), Lease));
        Assert.Equal(expected, second.Payload);
    }

    [Fact]
    public void CompletedPayloadRemainsDeduplicatedOnRescan()
    {
        using var files = new TestFiles();
        var queue = Open(files);
        queue.Enqueue(Batches.Valid(), Now);
        queue.Complete(Assert.IsType<Job>(queue.Claim(Now, Lease)), Now);

        Assert.False(queue.Enqueue(Batches.Valid(), Now + TimeSpan.FromDays(1)));
        Assert.Equal(1, queue.Stats()["succeeded"]);
    }

    [Fact]
    public void PendingCountQuotaIncludesClaimedButUnfinishedJobs()
    {
        using var files = new TestFiles();
        var queue = new JobQueue(new QueueOptions(files.QueuePath, MaxPendingJobs: 1));
        queue.Initialize();
        queue.Enqueue(Batches.Valid("first"), Now);
        queue.Claim(Now, Lease);

        Assert.Throws<QueueCapacityException>(() => queue.Enqueue(Batches.Valid("second"), Now));
        Assert.Equal(1, queue.Stats()["running"]);
    }

    [Fact]
    public void PendingByteQuotaRejectsWithoutDroppingAcceptedJob()
    {
        using var files = new TestFiles();
        var first = Batches.Valid("first");
        var queue = new JobQueue(new QueueOptions(files.QueuePath, MaxPendingBytes: first.Length));
        queue.Initialize();
        queue.Enqueue(first, Now);

        Assert.Throws<QueueCapacityException>(() => queue.Enqueue(Batches.Valid("second"), Now));
        Assert.False(queue.Enqueue(first, Now));
        Assert.Equal(first, Assert.IsType<Job>(queue.Claim(Now, Lease)).Payload);
    }

    [Fact]
    public void SuccessfulJobClearsRawPayloadButKeepsItsDedupReceipt()
    {
        using var files = new TestFiles();
        var payload = Batches.Valid();
        var queue = new JobQueue(new QueueOptions(files.QueuePath, MaxPendingJobs: 1, MaxPendingBytes: payload.Length));
        queue.Initialize();
        queue.Enqueue(payload, Now);
        queue.Complete(Assert.IsType<Job>(queue.Claim(Now, Lease)), Now);

        Assert.Equal(0, queue.Stats()["retained_bytes"]);
        Assert.False(queue.Enqueue(payload, Now));
        Assert.True(queue.Enqueue(Batches.Valid("two"), Now));
    }

    [Fact]
    public void FailedJobsRetainBytesAndStillCountAgainstCapacity()
    {
        using var files = new TestFiles();
        var payload = Batches.Valid();
        var queue = new JobQueue(new QueueOptions(files.QueuePath, MaxPendingJobs: 1));
        queue.Initialize();
        queue.Enqueue(payload, Now);
        queue.Fail(Assert.IsType<Job>(queue.Claim(Now, Lease)), "INVALID_BATCH_JSON", false, Now, 5, TimeSpan.Zero);

        Assert.Equal(payload.Length, queue.Stats()["retained_bytes"]);
        Assert.Equal(1, queue.Stats()["failed"]);
        Assert.Throws<QueueCapacityException>(() => queue.Enqueue(Batches.Valid("next"), Now));
    }

    [Fact]
    public void RetainedQuotaDoesNotSilentlyForgetCompletedDedupKeys()
    {
        using var files = new TestFiles();
        var queue = new JobQueue(new QueueOptions(files.QueuePath, MaxRetainedJobs: 1));
        queue.Initialize();
        queue.Enqueue(Batches.Valid("first"), Now);
        queue.Complete(Assert.IsType<Job>(queue.Claim(Now, Lease)), Now);

        Assert.Throws<QueueCapacityException>(() => queue.Enqueue(Batches.Valid("second"), Now));
        Assert.False(queue.Enqueue(Batches.Valid("first"), Now));
    }

    [Fact]
    public void ExistingUnmarkedDatabaseIsRefusedWithoutChangingIt()
    {
        using var files = new TestFiles();
        using (var db = new Microsoft.Data.Sqlite.SqliteConnection($"Data Source={files.QueuePath};Pooling=False"))
        {
            db.Open();
            using var command = db.CreateCommand();
            command.CommandText = "CREATE TABLE vendors(id TEXT PRIMARY KEY); INSERT INTO vendors VALUES ('keep-me');";
            command.ExecuteNonQuery();
        }
        var original = File.ReadAllBytes(files.QueuePath);
        var entries = Directory.GetFileSystemEntries(files.Root).Order().ToArray();

        Assert.ThrowsAny<Exception>(() => new JobQueue(new QueueOptions(files.QueuePath)).Initialize());

        Assert.Equal(original, File.ReadAllBytes(files.QueuePath));
        Assert.Equal(entries, Directory.GetFileSystemEntries(files.Root).Order().ToArray());
    }

    [Fact]
    public void ExistingEmptyFileIsNotSilentlyAdoptedAsQueueDatabase()
    {
        using var files = new TestFiles();
        File.WriteAllBytes(files.QueuePath, []);
        Assert.ThrowsAny<Exception>(() => new JobQueue(new QueueOptions(files.QueuePath)).Initialize());
        Assert.Empty(File.ReadAllBytes(files.QueuePath));
    }

    private static JobQueue Open(TestFiles files, int maxAttempts = 5)
    {
        var queue = new JobQueue(new QueueOptions(files.QueuePath, MaxAttempts: maxAttempts));
        queue.Initialize();
        return queue;
    }
}
