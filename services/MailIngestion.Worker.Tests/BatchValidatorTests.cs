using Xunit;

namespace Procurement.MailIngestion.Tests;

public sealed class BatchValidatorTests
{
    [Theory]
    [InlineData(Batches.Purchase, "connector")]
    [InlineData(Batches.Invoice, "graph")]
    [InlineData(Batches.Purchase, "offline_import")]
    public void AcceptsAuthorizedNormalizedEnvelopes(string mailbox, string sourceKind) =>
        BatchValidator.Validate(Batches.Valid(mailbox: mailbox, sourceKind: sourceKind));

    [Fact]
    public void OmittedSourceKindUsesExistingOfflineImportContract() =>
        BatchValidator.Validate(Batches.Serialize(new { mailbox = Batches.Purchase, messages = new[] { Batches.Message() } }));

    [Theory]
    [InlineData("{\"mailbox\":\"purchase@procure.example\",\"mailbox\":\"invoice@procure.example\",\"messages\":[]}")]
    [InlineData("{\"mailbox\":\"purchase@procure.example\",\"messages\":[],\"extra\":1}")]
    [InlineData("{\"mailbox\":\"attacker@example.test\",\"messages\":[]}")]
    [InlineData("{\"mailbox\":\"purchase@procure.example\",\"messages\":{},\"source_kind\":\"connector\"}")]
    [InlineData("{\"mailbox\":\"purchase@procure.example\",\"messages\":[],\"source_kind\":\"power_automate\"}")]
    [InlineData("{\"mailbox\":\"purchase@procure.example\",\"messages\":[")]
    [InlineData("[]")]
    [InlineData("null")]
    public void RejectsMalformedAmbiguousOrOutOfScopeEnvelope(string json) => Reject(Batches.Raw(json));

    [Fact]
    public void DuplicateKeysAreRejectedInsideMessagesToo()
    {
        var json = System.Text.Encoding.UTF8.GetString(Batches.Valid());
        json = json.Replace("\"is_read\":true", "\"is_read\":true,\"is_read\":false", StringComparison.Ordinal);
        Reject(Batches.Raw(json));
    }

    [Fact]
    public void MixedMailboxBatchIsRejected()
    {
        var wrongMailbox = Batches.Message(mailbox: Batches.Invoice);
        Reject(Batches.Envelope(wrongMailbox));
    }

    [Fact]
    public void UnreadMessageIsRejectedBeforeRawMailCanEnterDurableQueue()
    {
        var unread = new Dictionary<string, object?> { ["mailbox"] = Batches.Purchase, ["is_read"] = false };
        var error = Assert.Throws<BatchValidationException>(() => BatchValidator.Validate(Batches.Envelope(unread)));
        Assert.Equal("UNREAD_MESSAGE_NOT_ALLOWED", error.Code);
    }

    [Theory]
    [InlineData("is_read")]
    [InlineData("mailbox")]
    [InlineData("message_id")]
    [InlineData("internet_message_id")]
    [InlineData("received_at")]
    [InlineData("sender")]
    public void ReadMessagesNeedUnambiguousSourceIdentity(string field)
    {
        var message = Batches.Message();
        message.Remove(field);
        Reject(Batches.Envelope(message));
    }

    [Theory]
    [InlineData("2026-10-05T12:00:00")]
    [InlineData("tomorrow")]
    public void TimestampMustContainTimezone(string timestamp)
    {
        var message = Batches.Message();
        message["received_at"] = timestamp;
        Reject(Batches.Envelope(message));
    }

    [Fact]
    public void AttachmentBase64MustBeWellFormed()
    {
        var message = Batches.Message();
        message["attachments"] = new[] { new { id = "a1", name = "stock.xlsx", content_base64 = "%%%not-base64%%%" } };
        Reject(Batches.Envelope(message));
    }

    [Fact]
    public void BatchHasHardMessageCountLimit()
    {
        var messages = Enumerable.Range(0, 101).Select(i => Batches.Message(i.ToString())).ToArray();
        Reject(Batches.Envelope(messages));
        BatchValidator.Validate(Batches.Envelope(messages.Take(100).ToArray()));
    }

    [Fact]
    public void InvalidUtf8IsNotSilentlyReplaced()
    {
        var valid = Batches.Valid();
        var position = Array.IndexOf(valid, (byte)'S');
        Assert.True(position > 0);
        valid[position] = 0xff;
        Reject(valid);
    }

    private static void Reject(byte[] payload)
    {
        var error = Assert.Throws<BatchValidationException>(() => BatchValidator.Validate(payload));
        Assert.False(string.IsNullOrWhiteSpace(error.Code));
        Assert.DoesNotContain("@", error.Code, StringComparison.Ordinal);
    }
}
