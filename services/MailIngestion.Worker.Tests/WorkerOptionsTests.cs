using Xunit;

namespace Procurement.MailIngestion.Tests;

public sealed class WorkerOptionsTests
{
    [Fact]
    public void ValidExplicitPathsCreateOnlyPrivateQueueStateDirectory()
    {
        using var files = new TestFiles();
        var options = Options(files);

        options.Validate();

        Assert.True(Directory.Exists(options.StateDirectory));
        Assert.False(File.Exists(options.QueueDatabase));
        Assert.Equal("synthetic-existing-business-db", File.ReadAllText(options.BusinessDatabase));
        if (!OperatingSystem.IsWindows())
        {
            var mode = File.GetUnixFileMode(options.StateDirectory);
            Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute, mode);
        }
    }

    [Theory]
    [InlineData("InboxDirectory")]
    [InlineData("StateDirectory")]
    [InlineData("PythonExecutable")]
    [InlineData("BackendDirectory")]
    [InlineData("BusinessDatabase")]
    public void RelativePathsCannotSelectAnAccidentalDatabaseOrExecutable(string field)
    {
        using var files = new TestFiles();
        var original = Options(files);
        var options = field switch
        {
            "InboxDirectory" => original with { InboxDirectory = "relative" },
            "StateDirectory" => original with { StateDirectory = "relative" },
            "PythonExecutable" => original with { PythonExecutable = "relative" },
            "BackendDirectory" => original with { BackendDirectory = "relative" },
            "BusinessDatabase" => original with { BusinessDatabase = "relative" },
            _ => throw new InvalidOperationException(),
        };
        Assert.Equal("ABSOLUTE_PATH_REQUIRED", Assert.Throws<WorkerConfigurationException>(() => options.Validate()).Code);
        Assert.False(Directory.Exists(options.StateDirectory));
    }

    [Fact]
    public void QueueCannotLiveInsideSyncFolder()
    {
        using var files = new TestFiles();
        var options = Options(files) with { StateDirectory = Path.Combine(files.Inbox, "state") };
        Assert.Equal("OVERLAPPING_DATA_PATHS", Assert.Throws<WorkerConfigurationException>(() => options.Validate()).Code);
        Assert.False(Directory.Exists(options.StateDirectory));
    }

    [Fact]
    public void SyncFolderCannotLiveInsideQueueDirectory()
    {
        using var files = new TestFiles();
        var options = Options(files) with { StateDirectory = files.Root };
        Assert.Equal("OVERLAPPING_DATA_PATHS", Assert.Throws<WorkerConfigurationException>(() => options.Validate()).Code);
    }

    [Fact]
    public void BusinessDatabaseCannotBeAFileInsideQueueDirectory()
    {
        using var files = new TestFiles();
        var options = Options(files);
        var state = Path.Combine(files.Root, "state");
        Directory.CreateDirectory(state);
        var business = Path.Combine(state, "procure.db");
        File.WriteAllText(business, "keep-existing-data");
        options = options with { BusinessDatabase = business };

        Assert.Equal("OVERLAPPING_DATA_PATHS", Assert.Throws<WorkerConfigurationException>(() => options.Validate()).Code);
        Assert.Equal("keep-existing-data", File.ReadAllText(business));
    }

    [Fact]
    public void SymlinkBusinessDatabaseIsRefusedWithoutFollowingAlias()
    {
        using var files = new TestFiles();
        var options = Options(files);
        var alias = Path.Combine(files.Root, "business-alias.sqlite");
        File.CreateSymbolicLink(alias, options.BusinessDatabase);

        Assert.Equal("SYMLINK_DATA_PATH_NOT_ALLOWED", Assert.Throws<WorkerConfigurationException>(() =>
            (options with { BusinessDatabase = alias }).Validate()).Code);
        Assert.Equal("synthetic-existing-business-db", File.ReadAllText(options.BusinessDatabase));
    }

    [Fact]
    public void SymlinkInboxDirectoryIsRefused()
    {
        using var files = new TestFiles();
        var options = Options(files);
        var alias = Path.Combine(files.Root, "inbox-alias");
        Directory.CreateSymbolicLink(alias, files.Inbox);

        Assert.Equal("SYMLINK_DATA_PATH_NOT_ALLOWED", Assert.Throws<WorkerConfigurationException>(() =>
            (options with { InboxDirectory = alias }).Validate()).Code);
    }

    [Fact]
    public void LeaseMustOutlastImporterTimeoutBySafetyMargin()
    {
        using var files = new TestFiles();
        var options = Options(files) with { ImportTimeoutSeconds = 120, LeaseSeconds = 140 };
        Assert.Equal("INVALID_LIMITS", Assert.Throws<WorkerConfigurationException>(() => options.Validate()).Code);
        Assert.False(Directory.Exists(options.StateDirectory));
    }

    [Fact]
    public void ExistingPublicStateDirectoryIsRejectedInsteadOfSilentlyChangingPermissions()
    {
        if (OperatingSystem.IsWindows()) return;
        using var files = new TestFiles();
        var options = Options(files);
        Directory.CreateDirectory(options.StateDirectory);
        const UnixFileMode original = UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute | UnixFileMode.OtherRead;
        File.SetUnixFileMode(options.StateDirectory, original);

        Assert.Equal("STATE_DIRECTORY_NOT_PRIVATE", Assert.Throws<WorkerConfigurationException>(() => options.Validate()).Code);
        Assert.Equal(original, File.GetUnixFileMode(options.StateDirectory));
    }

    [Fact]
    public void ReadOnlyStatusDoesNotCreateMissingStateDirectory()
    {
        using var files = new TestFiles();
        var options = Options(files);
        Assert.Equal("QUEUE_NOT_INITIALIZED", Assert.Throws<WorkerConfigurationException>(() => options.Validate(createState: false)).Code);
        Assert.False(Directory.Exists(options.StateDirectory));
    }

    [Fact]
    public void UnknownConfigurationFieldsAreRejected()
    {
        using var files = new TestFiles();
        var options = Options(files);
        var config = Path.Combine(files.Root, "config.json");
        var json = System.Text.Json.JsonSerializer.Serialize(options);
        File.WriteAllText(config, json[..^1] + ",\"RunShellCommand\":\"not permitted\"}");

        Assert.Equal("INVALID_CONFIG", Assert.Throws<WorkerConfigurationException>(() => WorkerOptions.Load(config)).Code);
    }

    private static WorkerOptions Options(TestFiles files)
    {
        var backend = Path.Combine(files.Root, "backend");
        Directory.CreateDirectory(Path.Combine(backend, "app"));
        File.WriteAllText(Path.Combine(backend, "app", "email_cli.py"), "# no executable business work in configuration tests\n");
        var executable = Path.Combine(files.Root, "python-placeholder");
        File.WriteAllText(executable, "not run");
        var business = Path.Combine(files.Root, "procure.sqlite");
        File.WriteAllText(business, "synthetic-existing-business-db");
        return new WorkerOptions
        {
            InboxDirectory = files.Inbox,
            StateDirectory = Path.Combine(files.Root, "state"),
            PythonExecutable = executable,
            BackendDirectory = backend,
            BusinessDatabase = business,
        };
    }
}
