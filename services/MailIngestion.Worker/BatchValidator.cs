using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace Procurement.MailIngestion;

public sealed class BatchValidationException : Exception
{
    public string Code { get; }
    public BatchValidationException(string code) : base(code) => Code = code;
}

/// <summary>
/// A defensive boundary for normalized, read-only-source batches. Python remains
/// the final authority for extraction and procurement semantics, not this worker.
/// </summary>
public static class BatchValidator
{
    public const int MaxInputBytes = 48 * 1024 * 1024;
    private const int MaxAttachmentBytes = 10 * 1024 * 1024;
    private const int MaxDecodedBatchBytes = 32 * 1024 * 1024;
    private static readonly HashSet<string> Mailboxes = new(StringComparer.Ordinal)
    { "purchase@procure.example", "invoice@procure.example" };
    private static readonly HashSet<string> EnvelopeKeys = new(StringComparer.Ordinal) { "mailbox", "messages", "source_kind" };
    private static readonly Regex Address = new(@"^[^\s<>@]+@[^\s<>@]+\.[^\s<>@]+$", RegexOptions.CultureInvariant | RegexOptions.NonBacktracking);
    private static readonly Regex Timezone = new(@"(?:Z|[+-]\d{2}:\d{2})$", RegexOptions.CultureInvariant | RegexOptions.NonBacktracking);

    public static void Validate(byte[] payload)
    {
        ArgumentNullException.ThrowIfNull(payload);
        if (payload.Length == 0 || payload.Length > MaxInputBytes) throw Error("BATCH_LIMIT");
        JsonDocument document;
        try
        {
            document = JsonDocument.Parse(payload, new JsonDocumentOptions
            { AllowTrailingCommas = false, CommentHandling = JsonCommentHandling.Disallow, MaxDepth = 32 });
        }
        catch (JsonException) { throw Error("INVALID_BATCH_JSON"); }
        try
        {
            using (document)
            {
                var root = document.RootElement;
                RejectDuplicateKeys(root);
                if (root.ValueKind != JsonValueKind.Object || root.EnumerateObject().Any(p => !EnvelopeKeys.Contains(p.Name)))
                    throw Error("INVALID_BATCH_ENVELOPE");
                var mailbox = RequiredText(root, "mailbox", 320);
                if (!Mailboxes.Contains(mailbox)) throw Error("MAILBOX_NOT_ALLOWED");
                if (root.TryGetProperty("source_kind", out var source) &&
                    (source.ValueKind != JsonValueKind.String || source.GetString() is not ("connector" or "graph" or "offline_import")))
                    throw Error("INVALID_SOURCE_KIND");
                if (!root.TryGetProperty("messages", out var messages) || messages.ValueKind != JsonValueKind.Array || messages.GetArrayLength() > 100)
                    throw Error("BATCH_LIMIT");
                long totalBytes = 0;
                foreach (var message in messages.EnumerateArray())
                {
                    if (message.ValueKind != JsonValueKind.Object || RequiredText(message, "mailbox", 320) != mailbox)
                        throw Error("MAILBOX_MISMATCH");
                    // Do not persist unread bodies even in the staging queue. The producer
                    // must supply only read messages, based on actual mailbox metadata.
                    if (!message.TryGetProperty("is_read", out var read) || read.ValueKind != JsonValueKind.True)
                        throw Error("UNREAD_MESSAGE_NOT_ALLOWED");
                    RequiredText(message, "message_id", 2048);
                    RequiredText(message, "internet_message_id", 2048);
                    var received = RequiredText(message, "received_at", 100);
                    if (!Timezone.IsMatch(received) || !DateTimeOffset.TryParse(received, CultureInfo.InvariantCulture,
                            DateTimeStyles.None, out _))
                        throw Error("SOURCE_TIMESTAMP_REQUIRED");
                    if (!message.TryGetProperty("sender", out var sender)) throw Error("SENDER_ADDRESS_REQUIRED");
                    var address = sender.ValueKind == JsonValueKind.Object ? RequiredText(sender, "address", 320) : Text(sender, 320, true);
                    if (!Address.IsMatch(address)) throw Error("SENDER_ADDRESS_REQUIRED");
                    OptionalText(message, "subject", 2000);
                    var body = OptionalText(message, "body", 512 * 1024);
                    totalBytes += Encoding.UTF8.GetByteCount(body);
                    OptionalText(message, "folder_path", 4000);
                    if (message.TryGetProperty("content_type", out var type) &&
                        (type.ValueKind != JsonValueKind.String || type.GetString() is not ("text" or "html" or "Text" or "HTML")))
                        throw Error("INVALID_CONTENT_TYPE");
                    if (message.TryGetProperty("attachments", out var attachments))
                    {
                        if (attachments.ValueKind != JsonValueKind.Array || attachments.GetArrayLength() > 20)
                            throw Error("ATTACHMENT_LIMIT");
                        foreach (var attachment in attachments.EnumerateArray())
                        {
                            if (attachment.ValueKind != JsonValueKind.Object) throw Error("INVALID_ATTACHMENT_METADATA");
                            RequiredText(attachment, "id", 2048);
                            RequiredText(attachment, "name", 255);
                            OptionalText(attachment, "skipped_reason", 100);
                            // JSON cannot carry Python's internal bytes value. Producers
                            // use content_base64; reject an ambiguous alternate field.
                            if (attachment.TryGetProperty("data", out var data) && data.ValueKind != JsonValueKind.Null)
                                throw Error("INVALID_ATTACHMENT_ENCODING");
                            if (attachment.TryGetProperty("content_base64", out var encoded) && encoded.ValueKind != JsonValueKind.Null)
                            {
                                var text = Text(encoded, MaxAttachmentBytes * 4 / 3 + 4, false);
                                totalBytes += Base64Length(text);
                            }
                        }
                    }
                    if (totalBytes > MaxDecodedBatchBytes) throw Error("BATCH_LIMIT");
                }
            }
        }
        catch (InvalidOperationException)
        {
            // JsonDocument may defer UTF-8 / surrogate decoding until a property
            // name or value is read. These are invalid inputs, not worker crashes.
            throw Error("INVALID_BATCH_JSON");
        }
    }

    private static int Base64Length(string encoded)
    {
        if (encoded.Length % 4 != 0) throw Error("INVALID_ATTACHMENT_ENCODING");
        var padding = encoded.EndsWith("==", StringComparison.Ordinal) ? 2 : encoded.EndsWith('=') ? 1 : 0;
        for (var index = 0; index < encoded.Length - padding; index++)
        {
            var value = encoded[index];
            if (!(value is >= 'A' and <= 'Z' or >= 'a' and <= 'z' or >= '0' and <= '9' or '+' or '/'))
                throw Error("INVALID_ATTACHMENT_ENCODING");
        }
        var size = encoded.Length / 4 * 3 - padding;
        if (size > MaxAttachmentBytes) throw Error("ATTACHMENT_LIMIT");
        return size;
    }

    private static void RejectDuplicateKeys(JsonElement value)
    {
        if (value.ValueKind == JsonValueKind.Object)
        {
            var keys = new HashSet<string>(StringComparer.Ordinal);
            foreach (var property in value.EnumerateObject())
            {
                if (!keys.Add(property.Name)) throw Error("DUPLICATE_JSON_KEY");
                RejectDuplicateKeys(property.Value);
            }
        }
        else if (value.ValueKind == JsonValueKind.Array)
            foreach (var element in value.EnumerateArray()) RejectDuplicateKeys(element);
    }

    private static string RequiredText(JsonElement owner, string name, int limit)
        => owner.TryGetProperty(name, out var value) ? Text(value, limit, true) : throw Error("INVALID_SOURCE_FIELD");

    private static string OptionalText(JsonElement owner, string name, int limit)
        => owner.TryGetProperty(name, out var value) ? Text(value, limit, false) : "";

    private static string Text(JsonElement value, int limit, bool required)
    {
        if (value.ValueKind != JsonValueKind.String) throw Error("INVALID_SOURCE_FIELD");
        var text = value.GetString()!;
        if (text.Length > limit || (required && string.IsNullOrWhiteSpace(text))) throw Error("INVALID_SOURCE_FIELD");
        return text;
    }

    private static BatchValidationException Error(string code) => new(code);
}
