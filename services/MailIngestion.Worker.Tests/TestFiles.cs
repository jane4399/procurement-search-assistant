using System.Text;
using System.Text.Json;

namespace Procurement.MailIngestion.Tests;

internal sealed class TestFiles : IDisposable
{
    public string Root { get; } = Path.Combine(CanonicalTempDirectory(), "procurement-worker-tests-" + Guid.NewGuid().ToString("N"));
    public string Inbox => Path.Combine(Root, "inbox");
    public string QueuePath => Path.Combine(Root, "jobs.sqlite");

    public TestFiles()
    {
        Directory.CreateDirectory(Inbox);
    }

    public string WriteBatch(string name, byte[] bytes, DateTimeOffset modified)
    {
        var path = Path.Combine(Inbox, name);
        File.WriteAllBytes(path, bytes);
        File.SetLastWriteTimeUtc(path, modified.UtcDateTime);
        return path;
    }

    public void Dispose()
    {
        // SQLite providers may retain pooled handles until all pools are cleared.
        Microsoft.Data.Sqlite.SqliteConnection.ClearAllPools();
        Directory.Delete(Root, recursive: true);
    }

    private static string CanonicalTempDirectory()
    {
        // macOS exposes /var as a symlink to /private/var. Production rejects
        // symlink ancestry, so ordinary test fixtures use the canonical target.
        var original = Path.GetFullPath(Path.GetTempPath());
        var current = Path.GetPathRoot(original)!;
        foreach (var segment in original[current.Length..].Split(Path.DirectorySeparatorChar, StringSplitOptions.RemoveEmptyEntries))
        {
            current = Path.Combine(current, segment);
            current = new DirectoryInfo(current).ResolveLinkTarget(returnFinalTarget: true)?.FullName ?? current;
        }
        return current;
    }
}

internal static class Batches
{
    public const string Purchase = "purchase@procure.example";
    public const string Invoice = "invoice@procure.example";

    public static Dictionary<string, object?> Message(string marker = "one", string mailbox = Purchase) => new()
    {
        ["mailbox"] = mailbox,
        ["message_id"] = "test-message-" + marker,
        ["internet_message_id"] = "<test-" + marker + "@example.test>",
        ["received_at"] = "2026-10-05T12:00:00Z",
        ["sender"] = "vendor@example.test",
        ["subject"] = "Synthetic stock response " + marker,
        ["body"] = "Product: dust pan\nOut of stock. Restock date: 2026-10-20.",
        ["content_type"] = "text",
        ["is_read"] = true,
        ["attachments"] = Array.Empty<object>(),
    };

    public static byte[] Valid(string marker = "one", string mailbox = Purchase, string sourceKind = "offline_import") =>
        Serialize(new Dictionary<string, object?>
        {
            ["mailbox"] = mailbox,
            ["source_kind"] = sourceKind,
            ["messages"] = new[] { Message(marker, mailbox) },
        });

    public static byte[] Envelope(params Dictionary<string, object?>[] messages) => Serialize(new Dictionary<string, object?>
    {
        ["mailbox"] = Purchase,
        ["source_kind"] = "connector",
        ["messages"] = messages,
    });

    public static byte[] Serialize(object value) => JsonSerializer.SerializeToUtf8Bytes(value);
    public static byte[] Raw(string value) => Encoding.UTF8.GetBytes(value);
}
