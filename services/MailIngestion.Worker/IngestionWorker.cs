using Microsoft.Data.Sqlite;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;

namespace Procurement.MailIngestion;

public sealed class IngestionRunner(WorkerOptions options, JobQueue queue,
    BatchDiscovery discovery, ProcessImporter importer, ILogger<IngestionRunner> logger)
{
    public async Task<bool> RunCycleAsync(CancellationToken token)
    {
        var scan = await discovery.ScanAsync(DateTimeOffset.UtcNow, token);
        logger.LogInformation("Scan queued={Queued} rejected={Rejected} deferred={Deferred} complete={Complete}",
            scan.Queued, scan.Rejected, scan.Deferred, scan.ScanComplete);
        var success = scan.Rejected == 0 && scan.Deferred == 0 && scan.ScanComplete;
        for (var i = 0; i < options.MaxJobsPerCycle; i++)
        {
            token.ThrowIfCancellationRequested();
            var job = queue.Claim(DateTimeOffset.UtcNow, TimeSpan.FromSeconds(options.LeaseSeconds));
            if (job is null) break;
            // Cancellation leaves the lease to expire. Never acknowledge a cancelled import.
            var result = await importer.ImportAsync(job.Payload, token);
            var delay = RetryDelay(job.Attempt);
            var acknowledged = result.Succeeded
                ? queue.Complete(job, DateTimeOffset.UtcNow)
                : queue.Fail(job, result.Code, result.Retryable, DateTimeOffset.UtcNow, options.MaxAttempts, delay);
            logger.LogInformation("Job {JobId} attempt={Attempt} code={Code} acknowledged={Acknowledged}",
                job.Id[..12], job.Attempt, result.Code, acknowledged);
            success &= result.Succeeded && acknowledged;
        }
        var remaining = queue.Stats();
        // Once-mode callers must not mistake a partial pass or pre-existing failed
        // work for an all-clear. Continuous mode keeps polling regardless of this flag.
        return success && remaining["pending"] == 0 && remaining["running"] == 0 && remaining["failed"] == 0;
    }

    internal static TimeSpan RetryDelay(int attempt) => TimeSpan.FromSeconds(
        Math.Min(900, 5 * Math.Pow(2, Math.Min(attempt - 1, 10))) + Random.Shared.Next(0, 5));
}

public sealed class IngestionWorker(IngestionRunner runner, WorkerOptions options,
    IHostApplicationLifetime lifetime, ILogger<IngestionWorker> logger) : BackgroundService
{
    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        try
        {
            while (!stoppingToken.IsCancellationRequested)
            {
                try { await runner.RunCycleAsync(stoppingToken); }
                catch (SqliteException e) when (e.SqliteErrorCode is 5 or 6)
                {
                    logger.LogWarning("QUEUE_BUSY");
                }
                await Task.Delay(TimeSpan.FromSeconds(options.PollSeconds), stoppingToken);
            }
        }
        catch (OperationCanceledException) when (stoppingToken.IsCancellationRequested) { }
        catch (Exception)
        {
            // Do not let Generic Host print raw exception text from confidential inputs.
            logger.LogError("WORKER_FAILED; inspect queue status and configuration");
            Environment.ExitCode = 1;
            lifetime.StopApplication();
        }
    }
}
