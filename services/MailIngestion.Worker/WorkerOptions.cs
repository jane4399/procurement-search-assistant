using System.Text.Json;
using System.Text.Json.Serialization;

namespace Procurement.MailIngestion;

public sealed record QueueOptions(string DatabasePath, int MaxPendingJobs = 1000,
    long MaxPendingBytes = 268435456, int MaxAttempts = 5, int MaxRetainedJobs = 10000);

public sealed class WorkerConfigurationException(string code) : Exception(code)
{
    public string Code { get; } = code;
}

public sealed record WorkerOptions
{
    public required string InboxDirectory { get; init; }
    public required string StateDirectory { get; init; }
    public required string PythonExecutable { get; init; }
    public required string BackendDirectory { get; init; }
    public required string BusinessDatabase { get; init; }
    public int PollSeconds { get; init; } = 60;
    public int ImportTimeoutSeconds { get; init; } = 120;
    public int LeaseSeconds { get; init; } = 180;
    public int MaxAttempts { get; init; } = 5;
    public int MaxJobsPerCycle { get; init; } = 20;
    public int MaxPendingJobs { get; init; } = 1000;
    public long MaxPendingBytes { get; init; } = 268435456;
    public int MaxRetainedJobs { get; init; } = 10000;
    [JsonIgnore] public string QueueDatabase => Path.Combine(StateDirectory, "queue.db");
    [JsonIgnore] public QueueOptions Queue => new(QueueDatabase, MaxPendingJobs,
        MaxPendingBytes, MaxAttempts, MaxRetainedJobs);

    public static WorkerOptions Load(string path)
    {
        try
        {
            if (!Path.IsPathFullyQualified(path) || new FileInfo(path).Length > 16384)
                throw new WorkerConfigurationException("INVALID_CONFIG");
            var result = JsonSerializer.Deserialize<WorkerOptions>(File.ReadAllBytes(path), new JsonSerializerOptions
            {
                UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
                PropertyNameCaseInsensitive = false
            });
            return result ?? throw new WorkerConfigurationException("INVALID_CONFIG");
        }
        catch (Exception e) when (e is JsonException or IOException or UnauthorizedAccessException)
        {
            throw new WorkerConfigurationException("INVALID_CONFIG");
        }
    }

    // Explicit paths prevent a scheduler from creating an unrelated procurement DB.
    // No auto-download, credential discovery, database migration, or source mutation.
    public void Validate(bool createState = true)
    {
        foreach (var path in new[] { InboxDirectory, StateDirectory, PythonExecutable, BackendDirectory, BusinessDatabase })
            if (string.IsNullOrWhiteSpace(path) || !Path.IsPathFullyQualified(path))
                throw new WorkerConfigurationException("ABSOLUTE_PATH_REQUIRED");
        if (!Directory.Exists(InboxDirectory) || !Directory.Exists(BackendDirectory)
            || !File.Exists(Path.Combine(BackendDirectory, "app", "email_cli.py"))
            || !File.Exists(PythonExecutable) || !File.Exists(BusinessDatabase))
            throw new WorkerConfigurationException("EXISTING_PATH_REQUIRED");
        if (PollSeconds is < 5 or > 86400 || ImportTimeoutSeconds is < 1 or > 1800
            || LeaseSeconds < ImportTimeoutSeconds + 30 || LeaseSeconds > 3600
            || MaxAttempts is < 1 or > 20 || MaxJobsPerCycle is < 1 or > 100
            || MaxPendingJobs is < 1 or > 10000 || MaxRetainedJobs < MaxPendingJobs
            || MaxRetainedJobs > 100000 || MaxPendingBytes is < 1 or > 1073741824)
            throw new WorkerConfigurationException("INVALID_LIMITS");
        NoLinks(InboxDirectory);
        NoLinks(StateDirectory);
        NoLinks(BusinessDatabase);
        NoLinks(QueueDatabase);
        // Neither source nor queue can contain the other. SQLite state must not sync to SharePoint.
        if (Contains(InboxDirectory, StateDirectory) || Contains(StateDirectory, InboxDirectory)
            || Contains(StateDirectory, BusinessDatabase) || Contains(InboxDirectory, BusinessDatabase))
            throw new WorkerConfigurationException("OVERLAPPING_DATA_PATHS");
        if (!Directory.Exists(StateDirectory))
        {
            if (!createState) throw new WorkerConfigurationException("QUEUE_NOT_INITIALIZED");
            if (OperatingSystem.IsWindows()) Directory.CreateDirectory(StateDirectory);
            else Directory.CreateDirectory(StateDirectory, UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute);
        }
        if (!OperatingSystem.IsWindows())
        {
            var publicBits = UnixFileMode.GroupRead | UnixFileMode.GroupWrite | UnixFileMode.GroupExecute
                | UnixFileMode.OtherRead | UnixFileMode.OtherWrite | UnixFileMode.OtherExecute;
            if ((File.GetUnixFileMode(StateDirectory) & publicBits) != 0)
                throw new WorkerConfigurationException("STATE_DIRECTORY_NOT_PRIVATE");
        }
    }

    private static bool Contains(string directory, string path)
    {
        var root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(directory));
        var candidate = Path.GetFullPath(path);
        // Conservative on macOS/Windows case-insensitive volumes.
        var comparison = OperatingSystem.IsLinux() ? StringComparison.Ordinal : StringComparison.OrdinalIgnoreCase;
        return candidate.Equals(root, comparison) || candidate.StartsWith(root + Path.DirectorySeparatorChar, comparison);
    }

    internal static void NoLinks(string path)
    {
        for (var current = Path.GetFullPath(path); current is not null; current = Path.GetDirectoryName(current))
            if ((File.Exists(current) || Directory.Exists(current))
                && (File.GetAttributes(current) & FileAttributes.ReparsePoint) != 0)
                throw new WorkerConfigurationException("SYMLINK_DATA_PATH_NOT_ALLOWED");
    }
}
