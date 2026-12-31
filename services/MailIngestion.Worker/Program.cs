using System.Text.Json;
using Microsoft.Data.Sqlite;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using Procurement.MailIngestion;

return await EntryPoint.RunAsync(args);

internal static class EntryPoint
{
    internal static async Task<int> RunAsync(string[] args)
    {
        using var shutdown = new CancellationTokenSource();
        ConsoleCancelEventHandler cancel = (_, e) => { e.Cancel = true; shutdown.Cancel(); };
        Console.CancelKeyPress += cancel;
        try
        {
            if (args.Length is < 2 or > 3 || args[0] != "--config"
                || (args.Length == 3 && args[2] is not ("--once" or "--status")))
                return Error("USAGE: --config ABSOLUTE_PATH [--once|--status]");
            var options = WorkerOptions.Load(args[1]);
            var statusOnly = args.Length == 3 && args[2] == "--status";
            options.Validate(createState: !statusOnly);
            var queue = new JobQueue(options.Queue);
            if (statusOnly)
            {
                Console.WriteLine(JsonSerializer.Serialize(new { ok = true, queue = queue.Stats(), failures = queue.FailureCounts() }));
                return 0;
            }
            var importer = new ProcessImporter(options);
            var ready = await importer.CheckAsync(shutdown.Token);
            if (!ready.Succeeded) return Error(ready.Code);
            // Fail-fast before Generic Host starts. A wrong business DB must never create a queue.
            queue.Initialize();
            var builder = Host.CreateApplicationBuilder(new HostApplicationBuilderSettings
            {
                Args = [], DisableDefaults = true
            });
            builder.Logging.ClearProviders();
            builder.Logging.AddJsonConsole(o => o.IncludeScopes = false);
            builder.Logging.AddFilter("Microsoft.Hosting.Lifetime", LogLevel.Warning);
            builder.Services.AddSingleton(options);
            builder.Services.AddSingleton(queue);
            builder.Services.AddSingleton(importer);
            builder.Services.AddSingleton(_ => new BatchDiscovery(options.InboxDirectory, queue));
            builder.Services.AddSingleton<IngestionRunner>();
            builder.Services.Configure<HostOptions>(o => o.ShutdownTimeout = TimeSpan.FromSeconds(15));
            if (args.Length == 2) builder.Services.AddHostedService<IngestionWorker>();
            using var host = builder.Build();
            if (args.Length == 3)
                return await host.Services.GetRequiredService<IngestionRunner>().RunCycleAsync(shutdown.Token) ? 0 : 1;
            await host.RunAsync(shutdown.Token);
            return Environment.ExitCode;
        }
        catch (WorkerConfigurationException e) { return Error(e.Code); }
        catch (OperationCanceledException) { return Error("WORKER_CANCELLED"); }
        catch (SqliteException e) when (e.SqliteErrorCode is 5 or 6) { return Error("QUEUE_BUSY"); }
        catch (Exception) { return Error("WORKER_FAILED"); }
        finally { Console.CancelKeyPress -= cancel; }
    }

    private static int Error(string code)
    {
        Console.Error.WriteLine(JsonSerializer.Serialize(new { ok = false, error_code = code }));
        return 1;
    }
}
